"""External expectations for the #258 test harness, never a live adapter."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
from threading import Barrier
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from scripted_delegist import Binding, Reply, deliver_pending, open_channel  # noqa: E402
from scripted_worker import Engine, Grant, Host, digest  # noqa: E402


FIXTURE = json.loads((HERE / "fixtures/delegist-mediation.json").read_text())
GRANT = Grant("coding", b"snapshot")
BINDING = Binding("a1", "s1", "fixture-dispatcher-1", "fixture-client-1",
                  "proposal-v1", digest(GRANT.source))


def identity_rule(evidence):
    """Contract-only oracle. No model identities are supplied by #258."""
    if evidence.get("selected") != "model-a":
        return "deny_selection"
    if evidence.get("observer") is not True:
        return "deny_observation"
    if evidence.get("fact") != "effective":
        return "hold_missing"
    if evidence.get("source") != "independent":
        return "hold_source"
    if (evidence.get("session"), evidence.get("request")) != ("s1", "r1"):
        return "hold_scope"
    actual = tuple(evidence.get(k) for k in ("provider", "account", "model", "variant"))
    if actual != ("local", "acct-a", "model-a", "v1"):
        return "hold_identity"
    return "matched_offline"


class ContractTest(unittest.TestCase):
    def test_identity_vectors_are_distinct_from_selection(self):
        control = dict(selected="model-a", observer=True, fact="effective",
                       source="independent", session="s1", request="r1",
                       provider="local", account="acct-a", model="model-a", variant="v1")
        cases = FIXTURE["identity"]
        self.assertEqual(len(cases), 12)
        self.assertEqual(cases["matched"], [{}, "matched_offline"])
        changed = set()
        for name, (patch, expected) in cases.items():
            with self.subTest(name=name):
                if name != "matched":
                    self.assertEqual(len(patch), 1)
                    self.assertNotEqual(expected, "matched_offline")
                    changed.add(tuple(patch.items()))
                self.assertEqual(identity_rule(control | patch), expected)
        self.assertEqual(len(changed), 11)
        self.assertEqual({entry[0][0] for entry in changed}, set(control))
        for key in control:
            with self.subTest(missing=key):
                partial = control.copy()
                del partial[key]
                self.assertNotEqual(identity_rule(partial), "matched_offline")


class IntakeInterrupted(Exception):
    pass


class CountingEngine(Engine):
    def __init__(self):
        super().__init__()
        self.interrupt = False
        self.calls = []

    def invoke(self, key, source, proposal):
        self.calls.append(key)
        response = super().invoke(key, source, proposal)
        if self.interrupt:
            raise IntakeInterrupted
        return response


class TranscriptTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "trial.db"
        self.engine = CountingEngine()
        self.bills = {}
        self.host = self.connect()
        self.addCleanup(lambda: self.host.db.close())
        self.previous_launches = 0

    def connect(self):
        return Host(self.path, self.engine, self.bills, lambda: 1)

    def restart(self):
        self.previous_launches += self.host.launches
        self.host.db.close()
        self.host = self.connect()

    def step(self, op):
        if op in ("open", "opaque", "replace", "reconnect"):
            binding = BINDING
            if op == "opaque":
                binding = replace(binding, client="opaque")
            if op == "replace":
                binding = replace(binding, attempt="a2", session="s2")
            result = open_channel(self.host, GRANT, binding, binding)
            if callable(result):
                self.peer = result
                return "ready"
            return result
        if op in ("request", "conflict"):
            result = self.peer("r1", "revise" if op == "conflict" else "propose")
            self.assertEqual((result.session, result.proposal), ("s1", "r1"))
            return result.disposition
        if op == "interrupt-after-intake":
            self.engine.interrupt = True
            with self.assertRaises(IntakeInterrupted):
                deliver_pending(self.host, BINDING)
            self.assertEqual(self.host.one("SELECT returned FROM requests"), (0,))
            return self.host.unresolved()
        if op in ("delay", "deliver"):
            self.engine.delay = op == "delay"
            result = deliver_pending(self.host, BINDING)
            if isinstance(result, Reply):
                self.assertEqual((result.session, result.proposal), ("s1", "r1"))
                return result.disposition
            return result
        if op == "restart":
            self.restart()
            return self.host.unresolved()
        if op == "bill":
            self.bills[self.engine.intake[0]] = 0
            return self.host.reconcile()
        if op == "confirm":
            self.engine.confirm(self.engine.intake[0])
            return self.host.reconcile()
        self.fail(op)

    def check_trace(self, name, operations):
        self.assertEqual(FIXTURE["version"], 1)
        steps = FIXTURE["traces"][name]
        self.assertEqual([s[0] for s in steps], operations.split())
        for op, reason, counts in steps:
            self.assertEqual(self.step(op), reason, op)
            starts, arrived, settled = self.host.counts()
            slots, = self.host.one("SELECT count(*) FROM requests")
            self.assertEqual([self.previous_launches + self.host.launches, slots, starts,
                              len(self.engine.intake), arrived, settled], counts, op)
            self.assertEqual(self.engine.calls, self.engine.intake)
            self.assertEqual(len(set(self.engine.calls)), len(self.engine.calls))

    def test_no_opaque_fallback(self):
        self.check_trace("opaque", "opaque")

    def test_crossing_without_return(self):
        self.check_trace("lost-return", "open request interrupt-after-intake restart "
                         "bill reconnect replace deliver")
        self.assertEqual(self.host.unresolved(), "unknown_exposure")

    def test_return_before_confirmation(self):
        self.check_trace("lost-confirmation", "open request delay request conflict "
                         "restart bill replace confirm bill deliver")
        self.assertEqual(self.host.counts(), (1, 1, 1))

    def test_competing_claims_for_same_attempt_at_last_slot(self):
        peer = open_channel(self.host, GRANT, BINDING, BINDING)
        for slot in range(1, 100):
            self.assertEqual(peer(f"p-{slot}", "propose").disposition,
                             "warning" if slot == 80 else "allocated")
            self.assertEqual(deliver_pending(self.host, BINDING).disposition, "billing_missing")
            self.bills[self.engine.intake[-1]] = 0
            self.assertEqual(self.host.reconcile(), "settled")
        self.restart()
        ready = Barrier(2, timeout=10)
        claimed = Barrier(2, timeout=10)
        binding = replace(BINDING, attempt="a2", session="s2")

        def contender():
            host = self.connect()
            try:
                ready.wait()
                channel = open_channel(host, GRANT, binding, binding)
                claimed.wait()
                if not callable(channel):
                    return host.launches, channel
                self.assertEqual(channel("last", "propose"), Reply("s2", "last", "allocated"))
                self.assertEqual(deliver_pending(host, binding), Reply("s2", "last", "billing_missing"))
                self.bills[self.engine.intake[-1]] = 0
                return host.launches, host.reconcile()
            finally:
                host.db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(contender) for _ in range(2)]
            loser, winner = sorted(f.result() for f in futures)
        self.assertEqual(winner, (1, "settled"))
        self.assertEqual(loser[0], 0)
        self.assertIn(loser[1], ("binding_reused", "binding_conflict"))
        self.restart()
        next_binding = replace(binding, attempt="a3", session="s3")
        next_peer = open_channel(self.host, GRANT, next_binding, next_binding)
        self.assertEqual(next_peer("extra", "propose"), Reply("s3", "extra", "cap_exhausted"))
        self.assertEqual(self.host.one("SELECT warned FROM trial"), (1,))
        self.assertEqual(self.host.counts(), (100, 100, 100))
        self.assertEqual(self.engine.calls, self.engine.intake)
        self.assertEqual([key[0] for key in self.engine.intake], list(range(1, 101)))
