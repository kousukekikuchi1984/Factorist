"""Offline acceptance cases from docs/p12-local-worker-design.md."""

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scripted_worker import Engine, Grant, Host, Worker, frame  # noqa: E402


class ScriptedWorkerTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "trial.db"
        self.tick = 1
        self.engine = Engine()
        self.bills = {}
        self.host = self.connect()
        self.addCleanup(lambda: self.host.db.close())

    def connect(self):
        return Host(self.path, self.engine, self.bills, lambda: self.tick)

    def reopen(self):
        self.host.db.close()
        self.host = self.connect()

    def worker(self, role="reasoning", expires=100):
        worker = self.host.open(role, Grant(role, role.encode(), expires))
        self.assertIsInstance(worker, Worker)
        return worker

    def check_counts(self, starts, arrivals, settled, intake):
        self.assertEqual(self.host.counts(), (starts, arrivals, settled))
        self.assertEqual(len(self.engine.intake), intake)

    def test_denied_before_launch(self):
        for grant, reason in (
            (Grant("coding", b"x", adapter="opaque"), "fanout_unenforceable"),
            (Grant("coding", b"x", isolated=False), "fanout_unenforceable"),
            (Grant("coding", b"x", expires=1), "expired"),
            (Grant("reasoning", b"x"), "wrong_role"),
        ):
            with self.subTest(grant=grant):
                self.assertEqual(self.host.open("coding", grant), reason)
                self.assertEqual(self.host.launches, 0)
                self.check_counts(0, 0, 0, 0)

    def test_bad_frame_or_substitution(self):
        worker = self.worker()
        good = frame("request", worker.source)
        for data in (good[:-1], b"x" * 517, good + good, b"\0\0\0\1!",
                     frame("bad id", worker.source), frame("request", worker.source, "retry")):
            self.assertEqual(worker.submit(data), "invalid_frame")
        self.assertEqual(worker.submit(frame("request", b"coding")), "input_mismatch")
        self.assertEqual(self.host.one("SELECT count(*) FROM requests"), (0,))
        self.check_counts(0, 0, 0, 0)

    def test_stop_resume_and_expiry(self):
        worker = self.worker(expires=2)
        self.assertEqual(worker.propose("first"), "allocated")
        self.assertEqual(worker.propose("second"), "pending_slot")
        self.host.stop("owner")
        self.host.stop("capacity")
        self.assertEqual(self.host.deliver(), "stop_active")
        self.assertEqual(self.host.resume("owner"), "cleared")
        self.assertEqual(self.host.deliver(), "stop_active")
        self.assertEqual(self.host.resume("capacity"), "cleared")
        self.check_counts(0, 0, 0, 0)
        self.tick = 2
        self.assertEqual(self.host.deliver(), "expired")
        self.check_counts(0, 0, 0, 0)

    def test_restart_cannot_mint_authority_for_pending_slot(self):
        self.assertEqual(self.worker().propose("first"), "allocated")
        self.reopen()
        self.assertEqual(self.host.deliver(), "stale_session")
        self.assertEqual(self.host.open("coding", Grant("coding", b"x")), "pending_slot")
        self.check_counts(0, 0, 0, 0)

    def test_resume_requires_separate_delivery_and_start_wins_stop(self):
        worker = self.worker()
        self.assertEqual(worker.propose("first"), "allocated")
        self.host.stop("owner")
        self.assertEqual(self.host.deliver(), "stop_active")
        self.assertEqual(self.host.resume("owner"), "cleared")
        self.check_counts(0, 0, 0, 0)
        self.assertEqual(self.host.deliver(), "billing_missing")
        self.host.stop("owner")
        self.assertEqual(self.host.resume("owner"), "billing_missing")
        self.bills[self.engine.intake[0]] = 0
        self.assertEqual(self.host.reconcile(), "settled")
        self.assertEqual(worker.propose("second"), "stop_active")
        self.check_counts(1, 1, 1, 1)

    def test_crash_after_marker(self):
        self.assertEqual(self.worker().propose("first"), "allocated")
        self.assertEqual(self.host.deliver(crash=True), "interrupted")
        self.reopen()
        self.host.stop("owner")
        self.assertEqual(self.host.resume("owner"), "unknown_exposure")
        self.assertEqual(self.host.deliver(), "unknown_exposure")
        self.assertEqual(self.host.one("SELECT returned FROM requests"), (0,))
        self.check_counts(1, 0, 0, 0)

    def test_return_without_confirmation_then_delayed_evidence(self):
        worker = self.worker()
        self.engine.delay = True
        self.assertEqual(worker.propose("first"), "allocated")
        self.assertEqual(self.host.deliver(), "unresolved_delivery")
        self.assertEqual(worker.propose("next"), "unresolved_delivery")
        key, = self.engine.intake
        self.bills[key] = 0
        self.reopen()
        self.assertEqual(self.host.one("SELECT returned FROM requests"), (1,))
        self.assertEqual(self.host.deliver(), "unresolved_delivery")
        self.assertEqual(self.host.reconcile(), "unresolved_delivery")
        self.check_counts(1, 0, 0, 1)
        self.engine.confirm(key)
        self.assertEqual(self.host.reconcile(), "settled")
        self.check_counts(1, 1, 1, 1)

    def test_arrival_without_zero_bill(self):
        worker = self.worker()
        self.assertEqual(worker.propose("first"), "allocated")
        self.assertEqual(self.host.deliver(), "billing_missing")
        self.assertEqual(worker.propose("next"), "billing_missing")
        self.reopen()
        key, = self.engine.intake
        self.bills[(*key[:2], "coding", key[3])] = 0
        self.assertEqual(self.host.reconcile(), "billing_missing")
        for invalid in (False, "free", 1):
            self.bills[key] = invalid
            self.assertEqual(self.host.reconcile(), "zero_unproven")
            self.check_counts(1, 1, 0, 1)

    def test_settled_replay_and_conflict(self):
        worker = self.worker("coding")
        self.assertEqual(worker.propose("first"), "allocated")
        self.assertEqual(worker.propose("first"), "pending")
        self.assertEqual(self.host.deliver(), "billing_missing")
        key, = self.engine.intake
        self.assertEqual(key[:3], (1, 1, "coding"))
        self.bills[key] = 0
        self.assertEqual(self.host.reconcile(), "settled")
        self.assertEqual(worker.propose("first"), "settled")
        self.assertEqual(worker.submit(frame("first", worker.source, "revise")), "conflict")
        self.reopen()
        self.assertEqual(self.host.reconcile(), "nothing_to_settle")
        self.assertEqual(self.host.deliver(), "no_pending_slot")
        self.check_counts(1, 1, 1, 1)

    def test_shared_cap_and_warning_survive_switch_and_reopen(self):
        worker = self.worker()
        for slot in range(1, 101):
            if slot == 80:
                previous = worker
                worker = self.worker("coding")
                self.assertEqual(previous.propose("stale"), "stale_session")
            if slot == 81:
                self.reopen()
                worker = self.worker("coding")
            self.assertEqual(worker.propose(f"p-{slot}"), "warning" if slot == 80 else "allocated")
            self.assertEqual(self.host.deliver(), "billing_missing")
            key = self.engine.intake[-1]
            self.assertEqual(key[0], slot)
            self.bills[key] = 0
            self.assertEqual(self.host.reconcile(), "settled")
        self.check_counts(100, 100, 100, 100)
        self.reopen()
        self.assertEqual(self.worker().propose("extra"), "cap_exhausted")
        self.assertEqual(self.host.deliver(), "no_pending_slot")
        self.assertEqual(self.host.one("SELECT warned FROM trial"), (1,))
        self.check_counts(100, 100, 100, 100)
