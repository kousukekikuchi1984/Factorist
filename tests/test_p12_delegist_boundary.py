"""Offline observations for the internal Delegist proposal boundary."""

from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scripted_delegist import Binding, Reply, deliver_pending, open_channel  # noqa: E402
from scripted_worker import Engine, Grant, Host, digest  # noqa: E402


class CodingChannelTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "host.db"
        self.engine = Engine()
        self.bills = {}
        self.host = Host(self.path, self.engine, self.bills, lambda: 1)
        self.addCleanup(lambda: self.host.db.close())
        self.grant = Grant("coding", b"fictional-snapshot")
        self.binding = Binding("attempt-1", "s1", "fixture-dispatcher-1",
                               "fixture-client-1", "proposal-v1", digest(self.grant.source))

    def connect(self):
        channel = open_channel(self.host, self.grant, self.binding, self.binding)
        self.assertTrue(callable(channel))
        return channel

    def counts(self, starts, intake, arrivals, settlements):
        self.assertEqual(self.host.counts(), (starts, arrivals, settlements))
        self.assertEqual(len(self.engine.intake), intake)

    def test_no_self_upgrade_or_unbound_launch(self):
        b = self.binding
        for change in (dict(protocol="observer"), dict(client="opaque-acp"),
                       dict(dispatcher="pinned-cli")):
            unsupported = replace(b, **change)
            self.assertEqual(open_channel(self.host, self.grant, unsupported, unsupported),
                             "fanout_unenforceable")
        self.assertEqual(open_channel(self.host, self.grant, b, None), "binding_missing")
        for field in vars(b):
            with self.subTest(field=field):
                other = replace(b, **{field: "different"})
                self.assertEqual(open_channel(self.host, self.grant, b, other),
                                 "binding_mismatch")
        for change, reason in ((dict(role="reasoning"), "wrong_role"),
                               (dict(adapter="opaque"), "fanout_unenforceable"),
                               (dict(isolated=False), "fanout_unenforceable"),
                               (dict(source=b"other"), "input_mismatch")):
            self.assertEqual(open_channel(self.host, replace(self.grant, **change), b, b),
                             reason)
        self.assertEqual(self.host.launches, 0)
        self.counts(0, 0, 0, 0)

    def test_peer_has_only_bounded_proposals(self):
        propose = self.connect()
        for args in (("x" * 33, "propose"), ("ok", "retry"), ("ok", {"permit": True}),
                     ("ok", "fallback"), ("ok", "settle"), ("ok", "deliver")):
            self.assertEqual(propose(*args), Reply("s1", "", "invalid_frame"))
        self.assertEqual(self.host.one("SELECT count(*) FROM requests"), (0,))
        self.counts(0, 0, 0, 0)

    def test_one_task_two_requests_and_replay(self):
        propose = self.connect()
        for i, operation in enumerate(("propose", "revise")):
            name = f"proposal-{i}"
            self.assertEqual(propose(name, operation), Reply("s1", name, "allocated"))
            self.assertEqual(propose(name, operation), Reply("s1", name, "pending"))
            self.assertEqual(propose("extra", operation).disposition, "pending_slot")
            self.counts(i, i, i, i)
            self.assertEqual(deliver_pending(self.host, self.binding),
                             Reply("s1", name, "billing_missing"))
            self.counts(i+1, i+1, i+1, i)
            self.bills[self.engine.intake[-1]] = 0
            self.assertEqual(self.host.reconcile(), "settled")
            self.assertEqual(propose(name, operation), Reply("s1", name, "settled"))
        self.assertEqual(propose("proposal-0", "revise").disposition, "conflict")
        self.assertEqual(deliver_pending(self.host, self.binding), "no_pending_slot")
        self.assertEqual(self.host.launches, 1)
        self.assertEqual(len(set(self.engine.intake)), 2)
        self.counts(2, 2, 2, 2)

    def test_pre_send_binding_drift_and_stop(self):
        propose = self.connect()
        self.assertEqual(propose("one", "propose").disposition, "allocated")
        for field in vars(self.binding):
            changed = replace(self.binding, **{field: "different"})
            self.assertEqual(deliver_pending(self.host, changed), "binding_mismatch")
        self.host.stop("owner")
        self.assertEqual(deliver_pending(self.host, self.binding), Reply("s1", "one", "stop_active"))
        self.counts(0, 0, 0, 0)

    def test_replaced_session_and_reused_identifiers(self):
        old = self.connect()
        for change in (dict(session="s2"), dict(attempt="attempt-2")):
            reused = replace(self.binding, **change)
            self.assertEqual(open_channel(self.host, self.grant, reused, reused), "binding_reused")
        self.binding = replace(self.binding, attempt="attempt-2", session="s2")
        current = self.connect()
        self.assertEqual(old("one", "propose"), Reply("s1", "one", "stale_session"))
        self.assertEqual(current("one", "propose"), Reply("s2", "one", "allocated"))
        self.counts(0, 0, 0, 0)

    def test_unconfirmed_return_blocks_relaunch_after_reopen(self):
        propose = self.connect()
        self.engine.delay = True
        self.assertEqual(propose("one", "propose").disposition, "allocated")
        self.assertEqual(deliver_pending(self.host, self.binding),
                         Reply("s1", "one", "unresolved_delivery"))
        self.assertEqual(propose("next", "revise").disposition, "unresolved_delivery")
        self.host.db.close()
        self.host = Host(self.path, self.engine, self.bills, lambda: 1)
        self.assertEqual(propose("one", "propose").disposition, "stale_session")
        self.assertEqual(deliver_pending(self.host, self.binding), "stale_session")
        self.assertEqual(open_channel(self.host, self.grant, self.binding, self.binding),
                         "binding_reused")
        new = replace(self.binding, attempt="attempt-2", session="s2")
        self.assertEqual(open_channel(self.host, self.grant, new, new), "unresolved_delivery")
        self.assertEqual(self.host.launches, 0)
        self.counts(1, 1, 0, 0)

    def test_interrupted_registration_rolls_back_before_launch(self):
        self.host.db.execute("""
            CREATE TRIGGER interrupt_open BEFORE UPDATE OF generation ON trial
            BEGIN SELECT RAISE(ABORT, 'interrupted'); END
        """)
        self.assertEqual(open_channel(self.host, self.grant, self.binding, self.binding),
                         "binding_conflict")
        self.assertEqual(self.host.one("SELECT count(*) FROM coding_sessions"), (0,))
        self.assertEqual(self.host.one("SELECT generation FROM trial"), (0,))
        self.assertEqual(self.host.launches, 0)
        self.counts(0, 0, 0, 0)
        self.host.db.execute("DROP TRIGGER interrupt_open")
        self.connect()
        self.assertEqual(self.host.launches, 1)
        self.assertEqual(self.host.one("SELECT generation FROM coding_sessions"), (1,))
