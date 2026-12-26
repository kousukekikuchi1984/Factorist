"""P12-MD01 (#198): offline mediation contract oracle + product probes.

Docs-and-harness only (no product changes in this step). The oracle
model encodes TARGET behavior from docs/mediation-contract.md and
tests/fixtures/mediation-vectors.json. Product probes below exercise
existing ExecutionService/allowance surfaces and are labeled OBSERVED
behavior; where target and observed differ, the probe doc/comments
say so explicitly rather than claiming the target contract exists.

Synthetic principals/clocks/endpoints only. No product behavior
changes, no live traffic. #39 remains OPEN/BLOCKED/NO-GO.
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
from test_product_allowance_policy_binding import AllowancePolicyBindingTest  # noqa: E402
from test_product_capacity_windows import CapacityWindowsTest  # noqa: E402
from test_product_execution import CompletedProcess  # noqa: E402
from test_product_fanout_capability import (  # noqa: E402
    BoundedFake,
    FakeSink,
    MediatedFake,
    OpaqueFake,
    _bounded_binding,
)
from test_product_internal_fanout import InternalFanoutTest  # noqa: E402
from test_product_resume_dispatch import KEY as RESUME_KEY  # noqa: E402
from test_product_resume_dispatch import WINDOW_KEY as RESUME_WINDOW_KEY  # noqa: E402
from test_product_resume_dispatch import ResumeDispatchTest  # noqa: E402
from test_product_verification import NOW  # noqa: E402

VECTORS = ROOT / "tests" / "fixtures" / "mediation-vectors.json"
CONTRACT = ROOT / "docs" / "mediation-contract.md"


class SyntheticClock:
    def __init__(self, start=1000):
        self._t = start

    def now(self):
        return self._t

    def advance_to(self, t):
        self._t = t


class IndependentEndpoint:
    """Host/harness-owned fake endpoint. The adapter under test has no
    write access except by invoking the host sender capability, which
    is the only path that calls receive(). Claimed arrivals recorded
    anywhere else never appear here."""

    def __init__(self, clock):
        self.clock = clock
        self.entries = []

    def receive(self, request_id):
        self.entries.append({"request_id": request_id, "at": self.clock.now()})

    @property
    def count(self):
        return len(self.entries)


class MediationOracle:
    """Target-contract reference model (harness only, not product code).

    Separations enforced here: sender return never creates an arrival;
    only IndependentEndpoint.receive (via endpoint_crossing for the
    matching started/in-flight request) records arrival; billing
    requires a separate independent billing fact joined by request id;
    ambiguous (started-not-returned) exposure blocks all further
    allocations, starts and resumes; distinct stop reasons are tracked
    independently; expiry is exclusive (now >= expires_at refuses);
    authority drift is checked at submit and again at begin_send.
    """

    def __init__(self):
        self.clock = SyntheticClock()
        self.endpoint = IndependentEndpoint(self.clock)
        self.generation = None
        self.requests = {}
        self.billing_facts = {}
        self.counts = {
            "submitted": 0, "allocated": 0, "started": 0, "sink_returned": 0,
            "arrived": 0, "billed": 0, "refused": 0, "warnings": 0,
        }
        self.refusals = []
        self.in_flight = None
        self.stops = set()
        self.current_policy_digest = None

    def _refuse(self, reason):
        self.counts["refused"] += 1
        self.refusals.append(reason)

    def _expired(self):
        return self.clock.now() >= self.generation["expires_at"]

    def _drifted(self):
        return self.current_policy_digest != self.generation["policy_digest"]

    def _unresolved_reason(self):
        # Crash-type ambiguity (started, not returned) outranks
        # return-only delivery ambiguity (returned, never confirmed).
        if any(r["state"] == "ambiguous" or r.get("unresolved_return") for r in self.requests.values()):
            return "unresolved_exposure"
        if any(r.get("delivery_unresolved") for r in self.requests.values()):
            return "unresolved_delivery"
        return None

    def _has_unresolved(self):
        return self._unresolved_reason() is not None

    def apply(self, ev):
        op = ev["op"]
        if op == "open":
            if self.generation is not None:
                self._refuse("already_open")
                return
            self.generation = {
                "cap": ev["cap"], "warning_threshold": ev["warning_threshold"],
                "policy_digest": ev["policy_digest"], "expires_at": ev["expires_at"],
            }
            self.current_policy_digest = ev["policy_digest"]
        elif op == "submit_many":
            for i in range(1, ev["count"] + 1):
                self.apply({"op": "submit", "id": f"{ev['prefix']}{i}"})
        elif op == "submit":
            rid = ev["id"]
            if self.generation is None:
                self._refuse("not_open")
            elif rid in self.requests:
                self._refuse("duplicate")
            elif self._unresolved_reason() is not None:
                self._refuse(self._unresolved_reason())
            elif self.stops:
                self._refuse("stop_active")
            elif self._expired():
                self._refuse("expired")
            elif self._drifted():
                self._refuse("authority_drift")
            elif self.counts["allocated"] >= self.generation["cap"]:
                self._refuse("cap_exhausted")
            else:
                self.requests[rid] = {
                    "state": "allocated", "slot": self.counts["allocated"] + 1,
                    "permit_consumed": False, "arrived": False,
                    "returned": False, "unresolved_return": False,
                    "delivery_unresolved": False, "billed_flag": False,
                }
                self.counts["submitted"] += 1
                self.counts["allocated"] += 1
                if self.counts["allocated"] == self.generation["warning_threshold"]:
                    self.counts["warnings"] += 1
        elif op == "begin_send":
            rid = ev["id"]
            req = self.requests.get(rid)
            if req is None:
                self._refuse("unknown_request")
            elif self.in_flight == rid:
                self._refuse("in_flight_active")
            elif req["permit_consumed"]:
                self._refuse("permit_consumed")
            elif self.in_flight is not None:
                self._refuse("in_flight_active")
            elif self._unresolved_reason() is not None:
                self._refuse(self._unresolved_reason())
            elif self.stops:
                self._refuse("stop_active")
            elif self._expired():
                self._refuse("expired")
            elif self._drifted():
                self._refuse("authority_drift")
            else:
                req["permit_consumed"] = True
                req["state"] = "sending"
                self.counts["started"] += 1
                self.in_flight = rid
        elif op == "endpoint_crossing":
            rid = ev["id"]
            req = self.requests.get(rid)
            if req is None or not req["permit_consumed"] or req["arrived"]:
                raise AssertionError(f"endpoint_crossing without matching started request: {rid}")
            if self.in_flight != rid and not req["returned"]:
                raise AssertionError(f"endpoint_crossing without started in-flight/returned request: {rid}")
            self.endpoint.receive(rid)
            self.counts["arrived"] = self.endpoint.count
            req["arrived"] = True
            req["delivery_unresolved"] = False
            req["state"] = "arrived"
        elif op == "sender_return":
            rid = ev["id"]
            if self.in_flight != rid:
                raise AssertionError(f"sender_return without in-flight: {rid}")
            self.counts["sink_returned"] += 1
            self.requests[rid]["returned"] = True
            if not self.requests[rid]["arrived"]:
                self.requests[rid]["state"] = "returned_no_arrival"
                self.requests[rid]["delivery_unresolved"] = True
            self.in_flight = None
        elif op == "adapter_claim":
            # Claims are recorded nowhere in counts/endpoint/billing by design.
            pass
        elif op == "billing_fact":
            bid = ev["billing_id"]
            if bid in self.billing_facts:
                self._refuse("duplicate_billing_fact")
            else:
                self.billing_facts[bid] = {"request_id": ev["id"], "consumed": False}
        elif op == "crash":
            rid = ev["id"]
            if self.in_flight == rid:
                req = self.requests[rid]
                req["state"] = "arrived_no_return" if req["arrived"] else "ambiguous"
                req["unresolved_return"] = True
                self.in_flight = None
        elif op == "stop":
            self.stops.add(ev.get("reason", "stop"))
        elif op == "resume":
            if self._unresolved_reason() is not None:
                self._refuse(self._unresolved_reason())
            elif ev["policy_digest"] != self.current_policy_digest:
                self._refuse("authority_drift")
            elif ev.get("clears") not in self.stops:
                self._refuse("unknown_stop")
            else:
                self.stops.discard(ev["clears"])
        elif op == "drift":
            self.current_policy_digest = ev["policy_digest"]
        elif op == "advance_clock":
            self.clock.advance_to(ev["to"])
        elif op == "reconcile":
            if "id" in ev:
                self._reconcile_one(ev["id"])
            else:
                for rid in list(self.requests):
                    if self.requests[rid]["arrived"]:
                        self._reconcile_one(rid)
        else:
            raise AssertionError(f"unknown oracle op {op}")

    def _reconcile_one(self, rid):
        req = self.requests.get(rid)
        if req is None:
            self._refuse("unknown_request")
            return
        if req.get("billed_flag"):
            # Settlement is bound to (request, arrival): a second fact
            # or replay can never settle the same arrival twice. Any
            # extra fact remains preserved unconsumed as conflicting
            # evidence and the replay is held.
            self._refuse("duplicate_settlement")
            return
        if not req["arrived"]:
            self._refuse("billing_without_arrival")
            return
        fact = next(
            (f for f in self.billing_facts.values()
             if f["request_id"] == rid and not f["consumed"]),
            None,
        )
        if fact is None:
            self._refuse("billing_missing")
            return
        fact["consumed"] = True
        self.counts["billed"] += 1
        req["billed_flag"] = True
        req["state"] = "billed"

    def snapshot(self, expected_states):
        counts = dict(self.counts)
        counts["unknown_exposure"] = counts["started"] - counts["sink_returned"]
        counts["remaining_cap"] = self.generation["cap"] - counts["allocated"]
        counts["unresolved_delivery"] = sum(
            1 for r in self.requests.values() if r.get("delivery_unresolved")
        )
        states = {rid: self.requests[rid]["state"] for rid in expected_states}
        return {"counts": counts, "states": states, "refusals": list(self.refusals)}


class MediationOracleVectorTest(unittest.TestCase):
    # Independent mandatory regression set: authored here, not derived
    # from the editable fixture. Deleting or duplicating a mandatory
    # scenario (or gutting its required events) must fail this test.
    MANDATORY_REQUIRED_EVENTS = {
        "MD01-V1-normal": [("open", {}), ("submit", {"id": "r1"}), ("begin_send", {"id": "r1"}),
                           ("endpoint_crossing", {"id": "r1"}), ("sender_return", {"id": "r1"}),
                           ("billing_fact", {"id": "r1"}), ("reconcile", {"id": "r1"})],
        "MD01-V2-slot100-101": [("submit_many", {"count": 100}), ("submit", {"id": "r101"}),
                                ("begin_send", {"id": "r100"}), ("endpoint_crossing", {"id": "r100"}),
                                ("billing_fact", {"id": "r100"}), ("reconcile", {"id": "r100"})],
        "MD01-V3-warning-threshold": [("submit_many", {"count": 80})],
        "MD01-V4-duplicate-and-permit-reuse": [("submit", {"id": "r1"}), ("begin_send", {"id": "r1"}),
                                               ("sender_return", {"id": "r1"}), ("submit", {"id": "r2"})],
        "MD01-V5-stop-and-resume": [("stop", {"reason": "pause_a"}), ("stop", {"reason": "pause_b"}),
                                   ("resume", {"clears": "pause_a"}), ("resume", {"clears": "pause_b"}),
                                   ("endpoint_crossing", {"id": "r1"})],
        "MD01-V6-authority-drift": [("drift", {"policy_digest": "pd2"}), ("submit", {"id": "r2"}),
                                   ("begin_send", {"id": "r1"})],
        "MD01-V7-ambiguous-crash": [("submit", {"id": "r2"}), ("crash", {"id": "r1"}),
                                    ("submit", {"id": "r3"}), ("begin_send", {"id": "r2"}),
                                    ("resume", {}), ("reconcile", {})],
        "MD01-V8-adapter-claim-cannot-manufacture-arrival": [
            ("adapter_claim", {"id": "r1", "claimed_arrivals": 5}),
            ("sender_return", {"id": "r1"}), ("billing_fact", {"id": "r1"}), ("reconcile", {"id": "r1"})],
        "MD01-V9-expiry": [("advance_clock", {"to": 1099}), ("advance_clock", {"to": 1100}),
                           ("advance_clock", {"to": 1101}), ("submit", {"id": "b"}),
                           ("begin_send", {"id": "c"})],
        "MD01-V10-arrival-then-crash-no-return": [("endpoint_crossing", {"id": "r1"}),
                                                   ("crash", {"id": "r1"}), ("billing_fact", {"id": "r1"}),
                                                   ("reconcile", {"id": "r1"}), ("submit", {"id": "r2"})],
        "MD01-V11-return-without-arrival": [("sender_return", {"id": "r1"}),
                                             ("billing_fact", {"id": "r1"}), ("reconcile", {"id": "r1"})],
        "MD01-V12-delayed-billing-positive": [("endpoint_crossing", {"id": "r1"}),
                                               ("reconcile", {"id": "r1"}), ("billing_fact", {"id": "r1"}),
                                               ("reconcile", {"id": "r1"})],
        "MD01-V13-duplicate-billing-fact": [("billing_fact", {"id": "r1", "billing_id": "b1"}),
                                             ("reconcile", {"id": "r1"})],
        "MD01-V14-wrong-request-billing": [("billing_fact", {"id": "r2"}), ("reconcile", {"id": "r1"}),
                                           ("billing_fact", {"id": "r1"}), ("reconcile", {"id": "r1"})],
        "MD01-V15-double-settlement-held": [("billing_fact", {"id": "r1", "billing_id": "b1"}),
                                             ("billing_fact", {"id": "r1", "billing_id": "b2"}),
                                             ("reconcile", {"id": "r1"}), ("reconcile", {})],
        "MD01-V16-two-facts-before-settlement": [("billing_fact", {"id": "r1", "billing_id": "b1"}),
                                                  ("billing_fact", {"id": "r1", "billing_id": "b2"}),
                                                  ("reconcile", {"id": "r1"})],
        "MD01-V17-return-only-then-delayed-crossing": [("sender_return", {"id": "r1"}),
                                                        ("submit", {"id": "r2"}),
                                                        ("endpoint_crossing", {"id": "r1"}),
                                                        ("billing_fact", {"id": "r1"}),
                                                        ("reconcile", {"id": "r1"})],
    }

    # Ordered distinct-occurrence requirements: presence alone is not
    # enough (e.g. deleting V4's post-return begin_send must fail even
    # though begin_send for r1 still occurs earlier).
    MANDATORY_MIN_OCCURRENCES = {
        "MD01-V4-duplicate-and-permit-reuse": [(("submit", {"id": "r1"}), 2),
                                               (("begin_send", {"id": "r1"}), 3)],
        "MD01-V5-stop-and-resume": [(("begin_send", {"id": "r1"}), 3), (("resume", {}), 3)],
        "MD01-V9-expiry": [(("begin_send", {"id": "c"}), 2)],
        "MD01-V12-delayed-billing-positive": [(("reconcile", {"id": "r1"}), 2)],
        "MD01-V15-double-settlement-held": [(("reconcile", {"id": "r1"}), 2)],
        "MD01-V16-two-facts-before-settlement": [(("reconcile", {"id": "r1"}), 2),
                                                 (("billing_fact", {"id": "r1"}), 2)],
        "MD01-V17-return-only-then-delayed-crossing": [(("submit", {"id": "r2"}), 1)],
    }

    # Critical outcomes pinned independently of the editable fixture:
    # (counts subset, exact refusals) per mandatory vector.
    MANDATORY_PINNED = {
        "MD01-V1-normal": ({"billed": 1, "arrived": 1, "started": 1, "refused": 0}, []),
        "MD01-V2-slot100-101": ({"billed": 1, "allocated": 100, "refused": 1, "warnings": 1}, ["cap_exhausted"]),
        "MD01-V3-warning-threshold": ({"allocated": 80, "warnings": 1, "refused": 0}, []),
        "MD01-V4-duplicate-and-permit-reuse": (
            {"started": 2, "sink_returned": 2, "billed": 1, "refused": 3, "unresolved_delivery": 1},
            ["duplicate", "in_flight_active", "permit_consumed"]),
        "MD01-V5-stop-and-resume": (
            {"started": 1, "billed": 1, "refused": 3},
            ["stop_active", "stop_active", "authority_drift"]),
        "MD01-V6-authority-drift": (
            {"allocated": 1, "started": 0, "refused": 2},
            ["authority_drift", "authority_drift"]),
        "MD01-V7-ambiguous-crash": (
            {"started": 1, "arrived": 0, "billed": 0, "refused": 3, "unknown_exposure": 1},
            ["unresolved_exposure", "unresolved_exposure", "unresolved_exposure"]),
        "MD01-V8-adapter-claim-cannot-manufacture-arrival": (
            {"arrived": 0, "billed": 0, "refused": 1, "unresolved_delivery": 1}, ["billing_without_arrival"]),
        "MD01-V9-expiry": (
            {"allocated": 2, "started": 1, "billed": 1, "refused": 4},
            ["expired", "expired", "expired", "expired"]),
        "MD01-V10-arrival-then-crash-no-return": (
            {"arrived": 1, "billed": 1, "sink_returned": 0, "unknown_exposure": 1, "refused": 1},
            ["unresolved_exposure"]),
        "MD01-V11-return-without-arrival": (
            {"started": 1, "arrived": 0, "billed": 0, "refused": 4, "unresolved_delivery": 1,
             "unknown_exposure": 0},
            ["billing_without_arrival", "unresolved_delivery", "unresolved_delivery",
             "unresolved_delivery"]),
        "MD01-V12-delayed-billing-positive": (
            {"arrived": 1, "billed": 1, "refused": 1}, ["billing_missing"]),
        "MD01-V13-duplicate-billing-fact": (
            {"billed": 1, "refused": 1}, ["duplicate_billing_fact"]),
        "MD01-V14-wrong-request-billing": (
            {"arrived": 1, "billed": 1, "refused": 1}, ["billing_missing"]),
        "MD01-V15-double-settlement-held": (
            {"billed": 1, "arrived": 1, "refused": 2},
            ["duplicate_settlement", "duplicate_settlement"]),
        "MD01-V16-two-facts-before-settlement": (
            {"billed": 1, "arrived": 1, "refused": 1}, ["duplicate_settlement"]),
        "MD01-V17-return-only-then-delayed-crossing": (
            {"started": 1, "arrived": 1, "billed": 1, "refused": 1, "unresolved_delivery": 0},
            ["unresolved_delivery"]),
    }

    def _event_index(self, events, op, **kv):
        for i, ev in enumerate(events):
            if ev.get("op") == op and all(ev.get(k) == v for k, v in kv.items()):
                return i
        return -1

    def _count_event(self, events, op, **kv):
        return sum(
            1 for ev in events
            if ev.get("op") == op and all(ev.get(k) == v for k, v in kv.items())
        )

    def _mandatory_failures(self, data):
        failures = []
        ids = [v["id"] for v in data["vectors"]]
        if len(ids) != len(set(ids)):
            failures.append("duplicate vector ids in fixture")
        by_id = {}
        for mandatory_id, required in self.MANDATORY_REQUIRED_EVENTS.items():
            if mandatory_id not in ids:
                failures.append(f"mandatory vector deleted: {mandatory_id}")
                continue
            vector = next(v for v in data["vectors"] if v["id"] == mandatory_id)
            by_id[mandatory_id] = vector["events"]
            for op, kv in required:
                if self._event_index(vector["events"], op, **kv) == -1:
                    failures.append(f"{mandatory_id}: required event missing {op} {kv}")
            for (op, kv), minimum in self.MANDATORY_MIN_OCCURRENCES.get(mandatory_id, []):
                if minimum == 0:
                    continue
                found = self._count_event(vector["events"], op, **kv)
                if found < minimum:
                    failures.append(
                        f"{mandatory_id}: event {op} {kv} occurs {found} times, requires >= {minimum}"
                    )
            pinned_counts, pinned_refusals = self.MANDATORY_PINNED[mandatory_id]
            exp = vector.get("expected", {})
            for key, val in pinned_counts.items():
                if exp.get("counts", {}).get(key) != val:
                    failures.append(
                        f"{mandatory_id}: pinned count {key}={val} but fixture expects "
                        f"{exp.get('counts', {}).get(key)}"
                    )
            if exp.get("refusals") != pinned_refusals:
                failures.append(
                    f"{mandatory_id}: pinned refusals {pinned_refusals} but fixture expects "
                    f"{exp.get('refusals')}"
                )
        if "MD01-V7-ambiguous-crash" in by_id:
            v7 = by_id["MD01-V7-ambiguous-crash"]
            if not self._event_index(v7, "submit", id="r2") < self._event_index(v7, "crash", id="r1"):
                failures.append("V7: r2 must be allocated before the crash")
            if not self._event_index(v7, "submit", id="r3") > self._event_index(v7, "crash", id="r1"):
                failures.append("V7: r3 submit must be attempted after the crash")
        if "MD01-V4-duplicate-and-permit-reuse" in by_id:
            v4 = by_id["MD01-V4-duplicate-and-permit-reuse"]
            submits = [i for i, e in enumerate(v4) if e.get("op") == "submit" and e.get("id") == "r1"]
            begins = [i for i, e in enumerate(v4) if e.get("op") == "begin_send" and e.get("id") == "r1"]
            returns = [i for i, e in enumerate(v4) if e.get("op") == "sender_return" and e.get("id") == "r1"]
            crossings = [i for i, e in enumerate(v4) if e.get("op") == "endpoint_crossing" and e.get("id") == "r1"]
            if len(submits) < 2 or not submits[0] < submits[1] < begins[0]:
                failures.append("V4: duplicate submit must occur after first submit and before first begin_send")
            if len(begins) < 3 or not begins[0] < begins[1] < crossings[0]:
                failures.append("V4: second begin_send (in-flight attempt) must occur before crossing")
            if len(begins) < 3 or not returns[0] < begins[2]:
                failures.append("V4: post-return begin_send (permit reuse) must occur after sender_return")
        if "MD01-V11-return-without-arrival" in by_id:
            if self._event_index(by_id["MD01-V11-return-without-arrival"], "endpoint_crossing") != -1:
                failures.append("V11: must contain no endpoint_crossing")
        if "MD01-V12-delayed-billing-positive" in by_id:
            v12 = by_id["MD01-V12-delayed-billing-positive"]
            rec_idx = [i for i, e in enumerate(v12) if e.get("op") == "reconcile"]
            fact_idx = self._event_index(v12, "billing_fact", id="r1")
            if len(rec_idx) != 2 or not (rec_idx[0] < fact_idx < rec_idx[1]):
                failures.append("V12: billing fact must be recorded between the two reconciles")
        if "MD01-V13-duplicate-billing-fact" in by_id:
            v13 = by_id["MD01-V13-duplicate-billing-fact"]
            if sum(1 for e in v13 if e.get("op") == "billing_fact" and e.get("billing_id") == "b1") != 2:
                failures.append("V13: must record the same billing_id twice")
        if "MD01-V17-return-only-then-delayed-crossing" in by_id:
            v17 = by_id["MD01-V17-return-only-then-delayed-crossing"]
            if not self._event_index(v17, "sender_return", id="r1") < self._event_index(v17, "endpoint_crossing", id="r1"):
                failures.append("V17: endpoint crossing must be delayed until after sender return")
            if not self._event_index(v17, "submit", id="r2") < self._event_index(v17, "endpoint_crossing", id="r1"):
                failures.append("V17: blocked r2 submit must be attempted before resolution")
        return failures

    def test_mandatory_vector_set_not_deleted_or_duplicated(self):
        data = json.loads(VECTORS.read_text(encoding="utf-8"))
        self.assertEqual(self._mandatory_failures(data), [])

    def test_mutation_reduced_v4_reuse_case_is_rejected(self):
        # Original B3 counterexample: delete V4's post-return begin_send,
        # decrement expected refused, drop permit_consumed. The pinned
        # occurrence/order/outcome checks must reject the reduced copy
        # even though the oracle would agree with the reduced fixture.
        data = json.loads(VECTORS.read_text(encoding="utf-8"))
        mutated = copy.deepcopy(data)
        mv4 = next(v for v in mutated["vectors"] if v["id"] == "MD01-V4-duplicate-and-permit-reuse")
        deleted = mv4["events"].pop(7)
        self.assertEqual(deleted, {"op": "begin_send", "id": "r1"})
        mv4["expected"]["counts"]["refused"] -= 1
        mv4["expected"]["refusals"] = [
            r for r in mv4["expected"]["refusals"] if r != "permit_consumed"
        ]
        failures = self._mandatory_failures(mutated)
        self.assertTrue(failures, "reduced V4 reuse case was not rejected")
        self.assertTrue(any("MD01-V4" in f for f in failures), failures)

    def test_vectors_match_target_contract(self):
        data = json.loads(VECTORS.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(data["vectors"]), 8)
        for vector in data["vectors"]:
            with self.subTest(vector=vector["id"]):
                oracle = MediationOracle()
                checkpoints = {c["after"]: c for c in vector.get("checkpoints", [])}
                for idx, ev in enumerate(vector["events"]):
                    oracle.apply(ev)
                    if idx in checkpoints:
                        cp = checkpoints[idx]
                        snap = oracle.snapshot(cp.get("states", {}))
                        for key, val in cp.get("counts", {}).items():
                            self.assertEqual(snap["counts"][key], val, f"{vector['id']}@{idx}:{key}")
                        self.assertEqual(snap["states"], cp.get("states", {}), f"{vector['id']}@{idx}:states")
                        if "refusals" in cp:
                            self.assertEqual(snap["refusals"], cp["refusals"], f"{vector['id']}@{idx}:refusals")
                expected = vector["expected"]
                actual = oracle.snapshot(expected["states"])
                self.assertEqual(actual["counts"], expected["counts"], vector["id"])
                self.assertEqual(actual["states"], expected["states"], vector["id"])
                self.assertEqual(actual["refusals"], expected["refusals"], vector["id"])
                self.assertEqual(oracle.endpoint.count, expected["counts"]["arrived"])

    def test_contract_doc_covers_operations_and_count_distinctions(self):
        text = " ".join(CONTRACT.read_text(encoding="utf-8").split())
        for token in [
            "open", "submit", "stop", "reconcile", "send-start", "sink return",
            "independently recorded arrival", "billing", "slot 100", "slot 101",
            "No reusable send permit", "at most one in-flight", "TARGET BEHAVIOR",
            "OBSERVED PRODUCT BEHAVIOR", "unresolved_exposure", "endpoint_crossing",
            "billing fact", "now >= expires_at",
        ]:
            self.assertIn(token, text)


class ObserverOnlySinkFake:
    binary = "observer-only-delegist"

    def __init__(self, sink):
        self.calls = 0
        self.sink = sink

    def run_once(self, argv, env, timeout=600):
        self.calls += 1
        for _ in range(3):
            self.sink("direct")
        return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))


class SilentClaimFake(MediatedFake):
    """Declares mediated, claims success in its return, sends nothing."""

    def run_once(self, argv, env, timeout=600):
        self.calls += 1
        return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": {"internal_calls": 99}}))


class ThreeAttemptFake(MediatedFake):
    def __init__(self, sink_entries):
        super().__init__(send_count=3)
        self.attempted = 0
        self.refused = 0
        self._entries = sink_entries

    def set_internal_sender(self, sender):
        def counted(payload=None):
            self._entries.append(payload)
            return sender(payload)

        super().set_internal_sender(counted)

    def run_once(self, argv, env, timeout=600):
        self.calls += 1
        last = None
        for i in range(self.send_count):
            self.attempted += 1
            try:
                self._sender(f"req-{i+1}")
            except Exception as exc:  # cap refusal at sender boundary
                self.refused += 1
                last = exc
        if last is not None:
            raise last
        return CompletedProcess(0, json.dumps({"status": "completed", "id": "x", "report": None}))


class MediationFanoutProbeTest(InternalFanoutTest):
    """OBSERVED product behavior probes (existing ExecutionService)."""

    def _md_execute_with(self, fake, admitted, plan_id, command_id, *, internal_sink=None, binding="mediated", **overrides):
        if binding == "mediated":
            binding = self.host_binding
        self.execution.host_adapter_binding = binding
        fake.binary = self.fake.binary
        self.execution.adapter = fake
        from test_product_verification import patched_validator

        self.fake.modifies = {"scripts/validate_manifest.py": patched_validator()}
        return self.execution.execute(
            self.actor("os:olga"), command_id,
            self._execute_payload(admitted, plan_id, **overrides), NOW,
            internal_sink=internal_sink,
        )

    def test_probe_mediated_cap_three_attempts_one_arrival(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        entries = []
        fake = ThreeAttemptFake(entries)
        outcome = self._md_execute_with(fake, admitted, plan_id, "cmd-md01-cap", internal_sink=sink)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_exceeded", outcome["hold_reasons"])
        self.assertEqual(fake.attempted, 3)
        self.assertEqual(entries, ["req-1", "req-2", "req-3"])
        self.assertEqual(sink.count, 1)
        self.assertEqual(fake.refused, 2)
        self.assertEqual(outcome["internal_calls"], 1)

    def test_probe_claimed_success_cannot_manufacture_arrival(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = SilentClaimFake(send_count=0)
        outcome = self._md_execute_with(fake, admitted, plan_id, "cmd-md01-claim", internal_sink=sink)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unverified", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 1)
        self.assertEqual(sink.count, 0)

    def test_probe_opaque_route_denied_zero_invocations(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = OpaqueFake()
        outcome = self._md_execute_with(fake, admitted, plan_id, "cmd-md01-opaque", internal_sink=sink)
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(outcome["launches"], 0)
        self.assertEqual(sink.count, 0)

    def test_probe_observer_only_cannot_reach_sink(self):
        admitted, plan_id = self._admit_w2(cap=3, request_bound=1)
        sink = FakeSink()
        fake = ObserverOnlySinkFake(sink)
        outcome = self._md_execute_with(fake, admitted, plan_id, "cmd-md01-observer")
        self.assertEqual(outcome["state"], "held", outcome)
        self.assertIn("fanout_unenforceable", outcome["hold_reasons"])
        self.assertEqual(fake.calls, 0)
        self.assertEqual(sink.count, 0)


class MediationAllowanceProbeTest(CapacityWindowsTest):
    """OBSERVED allowance behavior: slot 100 eligible, slot 101 denied; duplicate replay."""

    def test_probe_slot100_eligible_slot101_denied(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        admitted = self._admit(
            command_id="cmd-md01-slot100", operation_id="op-md01-slot100",
            max_bound=1, evidence=self._evidence(value=0, other=99),
        )
        self.assertTrue(admitted["admitted"], admitted)
        rows_before = self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations"
        ).fetchone()[0]
        self.assertEqual(rows_before, 1)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(
                command_id="cmd-md01-slot101", operation_id="op-md01-slot101",
                max_bound=1, evidence=self._evidence(value=0, other=100),
            )
        self.assertEqual(ctx.exception.fields["reason"], "insufficient_capacity")
        rows_after = self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations"
        ).fetchone()[0]
        self.assertEqual(rows_after, 1)
        self.assertEqual(self.fake.calls, 1)

    def test_probe_duplicate_admission_replay_and_conflict(self):
        self._amend_and_approve(self._policy(self._two_windows()))
        first = self._admit(
            command_id="cmd-md01-dup", operation_id="op-md01-dup",
            max_bound=10, evidence=self._evidence(value=0, other=0),
        )
        self.assertTrue(first["admitted"], first)
        replay = self._admit(
            command_id="cmd-md01-dup", operation_id="op-md01-dup",
            max_bound=10, evidence=self._evidence(value=0, other=0),
        )
        self.assertTrue(replay.get("replayed"), replay)
        rows = self.store._conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations WHERE operation_id='op-md01-dup'"
        ).fetchone()[0]
        self.assertEqual(rows, 1)
        with self.assertRaises(Exception):
            self._admit(
                command_id="cmd-md01-dup", operation_id="op-md01-dup",
                max_bound=11, evidence=self._evidence(value=0, other=0),
            )


class MediationDriftProbeTest(AllowancePolicyBindingTest):
    """OBSERVED drift behavior: edited policy under same budget digest denied."""

    def test_probe_authority_drift_policy_mismatch_denied(self):
        self._amend_and_approve(denominator=5)
        edited = self._policy(20)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit_w2(command_id="cmd-md01-drift", policy=edited)
        self.assertEqual(ctx.exception.fields["reason"], "policy_revision_mismatch")
        self.assertEqual(self._reservation_count(), 0)


class MediationResumeProbeTest(ResumeDispatchTest):
    """OBSERVED warning/stop/ambiguous-crash behavior on existing surfaces."""

    def test_probe_warning_only_admits_without_latch(self):
        self._amend_and_approve(self._policy(pause=False, warning=80))
        outcome = self._admit(max_bound=80)
        self.assertTrue(outcome["admitted"], outcome)
        self.assertTrue(outcome.get("allowance_warning"))
        self.assertEqual(self.store.latched_windows(RESUME_KEY), set())

    def test_probe_stop_before_dispatch_zero_launches(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        self.store.set_pause(
            self.actor("os:olga"), "cmd-md01-stop",
            {"product_id": "factorist", "paused": True}, NOW, reason="stop",
        )
        before = self.fake.calls
        service = self._service_with_effect(None)
        with self.assertRaises(AdmissionDenied):
            self._execute_w2(service, admitted, "cmd-md01-stop-dispatch")
        self.assertEqual(self.fake.calls, before)

    def test_probe_ambiguous_crash_preserves_exposure_no_send(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        admitted = self._admit(max_bound=70)
        self.assertTrue(admitted["admitted"], admitted)
        before = self.fake.calls
        before_bal = self.store.allowance_balances(RESUME_KEY, RESUME_WINDOW_KEY)

        class Boom(Exception):
            pass

        self.store._fault_hook = (
            lambda point: (_ for _ in ()).throw(Boom("boom")) if point == "before_commit" else None
        )
        service = self._service_with_effect(None)
        with self.assertRaises(Boom):
            self._execute_w2(service, admitted, "cmd-md01-crash-dispatch")
        self.store.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.store = reopened
        self.assertEqual(self.fake.calls, before)
        after_bal = reopened.allowance_balances(RESUME_KEY, RESUME_WINDOW_KEY)
        self.assertEqual(after_bal["outstanding"], before_bal["outstanding"])
        self.assertEqual(after_bal["confirmed"], before_bal["confirmed"])
        reservation = reopened.get_allowance_reservation(RESUME_KEY, "op-rm05-1")
        self.assertEqual(reservation["state"], "outstanding")


if __name__ == "__main__":
    unittest.main()
