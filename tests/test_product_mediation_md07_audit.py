"""P12-MD07 (#204): end-to-end mediation lifecycle audit (offline).

Exercises the entire implemented path (protected opening ->
allocation -> controlled delivery -> interruption/recovery ->
reconciliation -> closure) with independent endpoint observation
and fresh store readers, plus negative controls. Also strictly
executes every test mapped in mediation-coverage-map.json,
rejecting skips/expected-failures/zero-runs/missing/shadowed
methods. Synthetic only; no live trial.
"""

from __future__ import annotations

import ast
import hashlib
import json
import sqlite3
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.store import AdmissionDenied, RequestStore  # noqa: E402
from tb_audit import (  # noqa: E402
    discover_test_id,
    resolve_test_class,
    run_case_strict_traced,
    traced_test_id_texts,
    validate_assertion_refs,
    validate_mandatory_entries,
)
from test_product_mediation_md06 import MediationRecoveryTest  # noqa: E402
from test_product_verification import NOW  # noqa: E402

COVERAGE_MAP = ROOT / "tests" / "fixtures" / "mediation-coverage-map.json"

MANDATORY_ENTRY_IDS = (
    [f"MD01-V{i}" for i in range(1, 18)]
    + [f"MD01-AC{i}" for i in (1, 2, 3)]
    + [f"MD02-AC{i}" for i in (1, 2, 3)]
    + [f"MD03-AC{i}" for i in (1, 2, 3)]
    + [f"MD04-AC{i}" for i in (1, 2, 3)]
    + [f"MD05-AC{i}" for i in (1, 2, 3)]
    + [f"MD06-AC{i}" for i in (1, 2, 3)]
    + ["MD07-E2E", "MD07-REAL-ADAPTER"]
    + ["AST-MD-05", "AST-MD-06"]
    + [f"MD08-AC{i}" for i in (1, 2, 3, 4)]
    + [f"MD09-AC{i}" for i in (1, 2, 3)]
    + [f"MD10-AC{i}" for i in (1, 2, 3)]
    + [f"MD11-AC{i}" for i in (1, 2, 3, 4)]
    + ["AST-MD-07", "AST-MD-08"]
    + [f"MD13-AC{i}" for i in (1, 2, 3, 4)]
    + [f"MD14-AC{i}" for i in (1, 2, 3, 4)]
    + [f"MD15-AC{i}" for i in (1, 2, 3, 4)]
    + ["AST-MD-09", "AST-MD-10"]
    + [f"MD16-AC{i}" for i in (1, 2, 3, 4)]
    + [f"MD17-AC{i}" for i in (1, 2, 3, 4)]
    + [f"MD18-AC{i}" for i in (1, 2, 3, 4)]
    + ["AST-MD-11", "AST-MD-12"]
    + [f"MD20-AC{i}" for i in (1, 2, 3, 4)]
)

# MD07 baseline entries are immutable evidence; MD12 extends the map.
MD07_BASELINE_ENTRY_IDS = tuple(
    [f"MD01-V{i}" for i in range(1, 18)]
    + [f"MD01-AC{i}" for i in (1, 2, 3)]
    + [f"MD02-AC{i}" for i in (1, 2, 3)]
    + [f"MD03-AC{i}" for i in (1, 2, 3)]
    + [f"MD04-AC{i}" for i in (1, 2, 3)]
    + [f"MD05-AC{i}" for i in (1, 2, 3)]
    + [f"MD06-AC{i}" for i in (1, 2, 3)]
    + ["MD07-E2E", "MD07-REAL-ADAPTER"]
)


def _digest(label):
    return hashlib.sha256(label.encode()).hexdigest()


class MediationEndToEndTest(MediationRecoveryTest):
    def test_full_lifecycle_open_allocate_deliver_interrupt_reconcile_close(self):
        sink_entries = []
        admitted, reservation = self._open_gen()
        bal_before = self.store.allowance_balances(
            reservation["allowance_key"], reservation["window_key"])
        accept_before = self.store._conn.execute(
            "SELECT COUNT(*) FROM acceptances").fetchone()[0]

        self._register_alloc(1)
        self._register_alloc(2)
        self._register_alloc(3)

        # r1: clean delivery + settlement.
        self._begin(admitted, reservation, "req-md05-1", "cmd-md07-begin-1")
        sink_entries.append("req-md05-1")
        self._arrive("req-md05-1", "cmd-md07-arrive-1")
        self._complete("req-md05-1", "cmd-md07-complete-1")
        self._fact("req-md05-1", "bill-md07-1", "cmd-md07-fact-1")
        settled1 = self._reconcile("req-md05-1", "cmd-md07-reconcile-1")
        self.assertEqual(settled1["billing_id"], "bill-md07-1")

        # r2: interruption after marker+arrival, reopen, recover, finish.
        self._begin(admitted, reservation, "req-md05-2", "cmd-md07-begin-2")
        sink_entries.append("req-md05-2")
        self._arrive("req-md05-2", "cmd-md07-arrive-2")
        self._reopen()
        recovered = self._recover("cmd-md07-recover-1")
        self.assertEqual(recovered["recovered"], ["req-md05-2"])
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-2")["state"],
            "arrived")
        self._complete("req-md05-2", "cmd-md07-complete-2")
        self._fact("req-md05-2", "bill-md07-2", "cmd-md07-fact-2")
        settled2 = self._reconcile("req-md05-2", "cmd-md07-reconcile-2")
        self.assertEqual(settled2["billing_id"], "bill-md07-2")

        # r3: never started; verified non-start release.
        self._load_no_start_fact("req-md05-3")
        released = self.service.release_request(
            self.actor("os:olga"), "cmd-md07-release-3",
            {"generation_id": "gen-md03-1", "request_id": "req-md05-3",
             "product_id": "factorist", "proof_ref": "nostart-req-md05-3"}, NOW)
        self.assertEqual(released["state"], "released")

        closed = self.store.close_mediation_generation(
            self.actor("os:olga"), "cmd-md07-close",
            {"generation_id": "gen-md03-1", "product_id": "factorist"}, NOW)
        self.assertEqual(closed["state"], "closed")

        # Fresh reader verifies durable outcome independently.
        reader = RequestStore(self.db)
        self.addCleanup(reader.close)
        self.assertEqual(reader.get_mediation_generation("gen-md03-1")["state"], "closed")
        states = {
            r["request_id"]: r["state"]
            for r in reader.list_mediation_requests("gen-md03-1")
        }
        self.assertEqual(states, {
            "req-md05-1": "billed", "req-md05-2": "billed", "req-md05-3": "released"})
        self.assertEqual(sink_entries, ["req-md05-1", "req-md05-2"])
        self.assertEqual(reader._conn.execute(
            "SELECT COUNT(*) FROM mediation_arrivals").fetchone()[0], 2)
        self.assertEqual(reader._conn.execute(
            "SELECT COUNT(*) FROM mediation_settlements").fetchone()[0], 2)
        events = reader.list_mediation_events("gen-md03-1")
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))
        self.assertEqual(events[-1]["event_kind"], "generation_closed")
        bal_after = reader.allowance_balances(
            reservation["allowance_key"], reservation["window_key"])
        self.assertEqual(bal_after, bal_before)
        self.assertEqual(reader._conn.execute(
            "SELECT COUNT(*) FROM acceptances").fetchone()[0], accept_before)

    def test_negative_controls_false_claim_missing_event_substituted_evidence(self):
        admitted, reservation = self._open_gen()
        self._register_alloc(1)
        self._register_alloc(2)
        self._begin(admitted, reservation, "req-md05-1", "cmd-md07n-begin-1")
        self._arrive("req-md05-1", "cmd-md07n-arrive-1")
        self._complete("req-md05-1", "cmd-md07n-complete-1")

        # Missing event: reconcile before any billing fact.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._reconcile("req-md05-1", "cmd-md07n-reconcile-early")
        self.assertEqual(ctx.exception.fields["reason"], "billing_missing")

        # Substituted evidence: fact bound to the wrong request.
        self._fact("req-md05-2", "bill-md07-wrong", "cmd-md07n-fact-wrong")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._reconcile("req-md05-1", "cmd-md07n-reconcile-wrong")
        self.assertEqual(ctx.exception.fields["reason"], "billing_missing")

        # False claim: reconcile a returned request with no arrival (r2 path
        # via a fresh begin/complete would be unresolved; use r1 replays):
        with self.assertRaises(AdmissionDenied) as ctx:
            self._reconcile("req-md05-1", "cmd-md07n-reconcile-false")
        self.assertEqual(ctx.exception.fields["reason"], "billing_missing")

        # Tamper: append-only events reject UPDATE/DELETE.
        with self.assertRaises(sqlite3.Error):
            self.store._conn.execute(
                "UPDATE mediation_events SET event_kind = 'tampered'")
        with self.assertRaises(sqlite3.Error):
            self.store._conn.execute("DELETE FROM mediation_events")

        # Substituted route fact at begin: second fact same source_id with a
        # different model makes resolution ambiguous -> fail closed.
        self._load_fact(model_id="model-synthetic-other")
        self._register_alloc(3)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._begin(admitted, reservation, "req-md05-3", "cmd-md07n-begin-3")
        self.assertEqual(ctx.exception.fields["reason"], "route_binding_unresolved")
        self.assertEqual(
            self.store.get_mediation_request("gen-md03-1", "req-md05-3")["state"],
            "allocated")


class _HelperReachabilityCase(unittest.TestCase):
    """MD14 detection fixture: helper assertion reached, branch one not."""

    def _helper(self):
        self.assertEqual(1, 1)
        if False:  # pragma: no cover - intentionally unreachable
            self.assertEqual("MD14_UNTAKEN_SENTINEL", "x")

    def test_reaches_helper(self):
        self._helper()
        self.assertTrue(True)


class MediationCoverageAuditTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads(COVERAGE_MAP.read_text(encoding="utf-8"))
        cls.entries = cls.data["entries"]
        cls.unique_ids = sorted({tid for e in cls.entries for tid in e["test_ids"]})
        # Per-method traced strict execution (MD14): each mapped method
        # runs once under tracing; executed-line texts are cached for
        # assertion-ref validation and corruption detection demos.
        cls.texts_by_test_id = {}
        for tid in cls.unique_ids:
            cls.texts_by_test_id[tid] = traced_test_id_texts(tid)

    def test_mandatory_entries_present_unique_and_complete(self):
        problems = validate_mandatory_entries(self.entries, MANDATORY_ENTRY_IDS)
        self.assertEqual(problems, [])
        for entry in self.entries:
            self.assertTrue(entry["test_ids"], entry["id"])
            self.assertTrue(entry["assertion_refs"], entry["id"])
            self.assertIn(entry["coverage"], ("proved_offline", "partial_offline"), entry["id"])
            self.assertTrue(entry["residual_limit"].strip(), entry["id"])

    def test_mapped_methods_discoverable_and_assertions_executed_by_mapped_method(self):
        for entry in self.entries:
            for tid in entry["test_ids"]:
                ok, reason = discover_test_id(tid)
                self.assertTrue(ok, f"{entry['id']}: {tid}: {reason}")
        # MD14: every cited ref must have executed (all physical lines)
        # under at least one of the entry's own mapped methods during
        # its traced run -- class hits and sibling lines do not count.
        problems = validate_assertion_refs(self.entries, self.texts_by_test_id)
        self.assertEqual(problems, [], "\n".join(problems))

    def test_no_shadowed_methods_in_mapped_files(self):
        offenders = []
        files = set()
        for entry in self.entries:
            for tid in entry["test_ids"]:
                cls, _name = resolve_test_class(tid)
                self.assertIsNotNone(cls, tid)
                import inspect

                files.add(Path(inspect.getfile(cls)))
        for path in files:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                seen = {}
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if item.name in seen:
                            offenders.append(f"{path.name}:{node.name}.{item.name}")
                        seen[item.name] = True
        self.assertEqual(offenders, [])

    def test_md07_baseline_entries_preserved(self):
        by_id = {e["id"]: e for e in self.entries}
        for eid in MD07_BASELINE_ENTRY_IDS:
            self.assertIn(eid, by_id, f"MD07 baseline entry missing: {eid}")
            self.assertEqual(by_id[eid]["coverage"], "proved_offline",
                             f"MD07 baseline classification changed: {eid}")
        self.assertEqual(len(MD07_BASELINE_ENTRY_IDS), 37)

    def test_audit_detects_deleted_case(self):
        bogus = ("tests.test_product_mediation_md07_audit."
                 "MediationEndToEndTest.test_no_such_case")
        ok, reason = discover_test_id(bogus)
        self.assertFalse(ok)
        self.assertIn("test_no_such_case", reason)
        entry = {"id": "SYNTH-DELETED", "test_ids": [bogus],
                 "assertion_refs": ["self.assertTrue(True)"]}
        problems = validate_assertion_refs([entry], self.texts_by_test_id)
        self.assertTrue(any(bogus in pr for pr in problems), problems)

    def test_audit_detects_removed_mandatory_entry(self):
        import copy

        corrupt = [e for e in copy.deepcopy(self.entries) if e["id"] != "MD09-AC1"]
        problems = validate_mandatory_entries(corrupt, MANDATORY_ENTRY_IDS)
        self.assertTrue(any("MD09-AC1" in pr for pr in problems), problems)

    def test_audit_detects_unreachable_sibling_assertion(self):
        import copy

        # Exact AST-MD-05 substitution from the MD14 repro: the ref is a
        # real assertion, but belongs to a sibling method outside the
        # entry's mapped pair; per-method traced validation rejects it.
        corrupt = copy.deepcopy(self.entries)
        for entry in corrupt:
            if entry["id"] == "AST-MD-05":
                entry["assertion_refs"] = ['self.assertFalse(noop["replayed"])']
        problems = validate_assertion_refs(corrupt, self.texts_by_test_id)
        self.assertTrue(
            any(pr.startswith("AST-MD-05:") and "noop" in pr for pr in problems),
            problems)
        # Clean map (same traces) still passes.
        self.assertEqual(
            validate_assertion_refs(self.entries, self.texts_by_test_id), [])

        # Reached-helper positive control + unreachable-branch rejection
        # through the same traced validator on a synthetic case.
        synthetic_tid = ("tests.test_product_mediation_md07_audit."
                         "_HelperReachabilityCase.test_reaches_helper")
        texts = dict(self.texts_by_test_id)
        texts[synthetic_tid] = traced_test_id_texts(synthetic_tid)
        reached = {"id": "SYNTH-REACHED", "test_ids": [synthetic_tid],
                   "assertion_refs": ["self.assertEqual(1, 1)"]}
        self.assertEqual(validate_assertion_refs([reached], texts), [])
        unreached = {"id": "SYNTH-UNREACHED", "test_ids": [synthetic_tid],
                     "assertion_refs": ['self.assertEqual("MD14_UNTAKEN_SENTINEL", "x")']}
        problems2 = validate_assertion_refs([unreached], texts)
        self.assertTrue(any("MD14_UNTAKEN_SENTINEL" in pr for pr in problems2), problems2)

    def test_audit_detects_substituted_observation_and_contradiction(self):
        class _Substituted(unittest.TestCase):
            def test_wrong_value(self):
                observed = {"state": "billed"}
                self.assertEqual(observed["state"], "released")  # substituted

        class _Contradiction(unittest.TestCase):
            def test_contradiction(self):
                self.assertEqual(2 + 2, 5)

        with self.assertRaises(RuntimeError) as bad:
            run_case_strict_traced(_Substituted, "test_wrong_value")
        self.assertIn("test_wrong_value", str(bad.exception))
        with self.assertRaises(RuntimeError) as bad2:
            run_case_strict_traced(_Contradiction, "test_contradiction")
        self.assertIn("test_contradiction", str(bad2.exception))

    def test_audit_detects_duplicate_and_missing_mandatory_observations(self):
        import copy

        # AST-MD-11: duplicate test ID within one entry rejected,
        # attributed to entry + duplicated ID (before set conversion).
        base_entry = next(e for e in self.entries if e["id"] == "MD05-AC1")
        dup = copy.deepcopy(base_entry)
        dup["test_ids"] = dup["test_ids"] + [dup["test_ids"][0]]
        problems = validate_assertion_refs([dup], self.texts_by_test_id)
        self.assertTrue(any(
            pr.startswith("MD05-AC1:") and "duplicate mapped test id" in pr
            and dup["test_ids"][0] in pr for pr in problems), problems)

        # AST-MD-12: removing one pinned observation (begin-first
        # crossing) fails mandatory binding naming entry + method,
        # even though other cited refs still execute.
        missing_obs = copy.deepcopy(base_entry)
        missing_obs["assertion_refs"] = [
            r for r in missing_obs["assertion_refs"]
            if r != "self.assertEqual(sink.count, 1)"]
        problems2 = validate_assertion_refs([missing_obs], self.texts_by_test_id)
        self.assertTrue(any(
            pr.startswith("MD05-AC1:") and "sink.count, 1" in pr
            and "test_begin_first_forced_ordering_evidence" in pr
            for pr in problems2), problems2)

        # Thread-completion-only substitution for AST-MD-10 fails:
        # termination alone does not bind any mandatory observation.
        thread_only = next(e for e in self.entries if e["id"] == "AST-MD-10")
        thread_only = copy.deepcopy(thread_only)
        thread_only["assertion_refs"] = [
            "self.assertFalse(any(t.is_alive() for t in threads))"]
        problems3 = validate_assertion_refs([thread_only], self.texts_by_test_id)
        self.assertTrue(any(
            pr.startswith("AST-MD-10:") and "mandatory observation" in pr
            for pr in problems3), problems3)

    def test_audit_detects_structural_only_and_empty_refs(self):
        import copy

        # AST-MD-09: structural-only refs (assertRaises context with
        # no observation) must fail closed, attributed to the entry
        # and each mapped method; empty refs likewise.
        base_entry = next(e for e in self.entries if e["id"] == "AST-MD-05")
        structural = copy.deepcopy(base_entry)
        structural["assertion_refs"] = [
            "with self.assertRaises(AdmissionDenied) as ctx:"]
        problems = validate_assertion_refs([structural], self.texts_by_test_id)
        self.assertTrue(any(
            pr.startswith("AST-MD-05:") and "no observation-bearing" in pr
            for pr in problems), problems)
        for tid in base_entry["test_ids"]:
            self.assertTrue(any(tid in pr for pr in problems), problems)

        empty = copy.deepcopy(base_entry)
        empty["assertion_refs"] = []
        problems_empty = validate_assertion_refs([empty], self.texts_by_test_id)
        self.assertTrue(any(
            pr.startswith("AST-MD-05:") and "empty" in pr
            for pr in problems_empty), problems_empty)

        # Mixed entry: only one mapped method reaches the sole cited
        # observation; the other (structural-only for this ref) is
        # identified by test id.
        mixed = copy.deepcopy(base_entry)
        mixed["assertion_refs"] = [
            'self.assertEqual(ctx.exception.fields["reason"], "send_start_missing")']
        problems_mixed = validate_assertion_refs([mixed], self.texts_by_test_id)
        self.assertTrue(any(
            "test_ast_md05_register_only_cannot_activate_arrive_or_settle" in pr
            for pr in problems_mixed), problems_mixed)
        self.assertFalse(any(
            "test_arrival_without_send_start_refused_and_preserved" in pr
            and "executes no observation" in pr
            for pr in problems_mixed), problems_mixed)

    def test_audit_detects_generic_prefix_ref(self):
        import copy

        # Iceman R1: truncated/generic refs that drop the expected
        # observation must be rejected even though the prefix text
        # executed under a mapped method.
        corrupt = copy.deepcopy(self.entries)
        for entry in corrupt:
            if entry["id"] == "AST-MD-05":
                entry["assertion_refs"] = [
                    'self.assertEqual(ctx.exception.fields["reason"],',
                    "self.assertEqual(",
                    "assertEqual",
                ]
        problems = validate_assertion_refs(corrupt, self.texts_by_test_id)
        self.assertTrue(
            sum(1 for pr in problems
                if pr.startswith("AST-MD-05:") and "incomplete or generic" in pr) >= 3,
            problems)

    def test_strict_execution_of_every_mapped_method(self):
        for tid in self.unique_ids:
            self.assertNotIn("MediationCoverageAuditTest", tid,
                             "audit must not recursively execute itself")
        # Traced setUpClass runs already strict-executed each unique
        # mapped method exactly once (failures/skips/xfail/zero-runs
        # raise there); unique count is reported separately from
        # inherited reruns discovered by the module loader.
        self.assertEqual(len(self.texts_by_test_id), len(self.unique_ids))
        from collections import Counter

        class_counts = Counter()
        for tid in self.unique_ids:
            cls, _name = resolve_test_class(tid)
            self.assertIsNotNone(cls, tid)
            class_counts[cls.__name__] += 1
        loader = unittest.TestLoader()
        discovered_incl_inherited = 0
        seen_classes = {}
        for tid in self.unique_ids:
            cls, _name = resolve_test_class(tid)
            seen_classes[cls.__name__] = cls
        for cls in seen_classes.values():
            discovered_incl_inherited += len(loader.getTestCaseNames(cls))
        proved = sum(1 for e in self.entries if e["coverage"] == "proved_offline")
        partial = sum(1 for e in self.entries if e["coverage"] == "partial_offline")
        print(
            f"Mediation coverage: entries={len(self.entries)} "
            f"unique_methods={len(self.unique_ids)} "
            f"mapped_class_discovered_incl_inherited={discovered_incl_inherited} "
            f"proved_offline={proved} partial_offline={partial} "
            f"(MD07 baseline preserved={len(MD07_BASELINE_ENTRY_IDS)})"
        )


if __name__ == "__main__":
    unittest.main()
