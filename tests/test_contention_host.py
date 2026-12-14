import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

from contention_host import ContentionError, SlotLedger  # noqa: E402


def concurrent_submits(ledger, submissions):
    barrier = threading.Barrier(len(submissions))
    results = {}
    errors = []

    def worker(submission):
        try:
            barrier.wait(timeout=10)
            results[submission["submission_id"]] = ledger.submit(
                submission["logical_id"],
                submission["submission_id"],
                submission["now"],
            )
        except BaseException as exc:  # noqa: BLE001 - re-raised on the test thread
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(submission,))
        for submission in submissions
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    if any(thread.is_alive() for thread in threads):
        raise AssertionError("submit workers did not finish")
    if errors:
        raise errors[0]
    return results


class DuplicateSubmissionTest(unittest.TestCase):
    def test_duplicate_does_not_reserve_again(self):
        ledger = SlotLedger(capacity=1)
        first = ledger.submit("logical-a", "sub-1", now=0.0)
        self.assertEqual(first["kind"], "reserved")
        second = ledger.submit("logical-a", "sub-2", now=1.0)
        self.assertEqual(second["kind"], "duplicate")
        state = ledger.snapshot()
        self.assertEqual(state["counts"]["attempts"], 1)
        self.assertEqual(state["counts"]["active_reservations"], 1)
        self.assertEqual(state["counts"]["duplicate_submissions"], 1)
        with self.assertRaises(ContentionError):
            ledger.authorize_launch("sub-2")
        self.assertEqual(
            ledger.authorize_launch("sub-1")["attempt_id"],
            first["attempt"]["attempt_id"],
        )

    def test_concurrent_duplicates_create_one_attempt(self):
        ledger = SlotLedger(capacity=1)
        submissions = [
            {"logical_id": "logical-a", "submission_id": f"sub-{i}", "now": 0.0}
            for i in range(8)
        ]
        results = concurrent_submits(ledger, submissions)
        kinds = sorted(result["kind"] for result in results.values())
        self.assertEqual(kinds, ["duplicate"] * 7 + ["reserved"])
        state = ledger.snapshot()
        self.assertEqual(state["counts"]["attempts"], 1)
        self.assertEqual(state["counts"]["duplicate_submissions"], 7)
        reserved = [
            submission_id
            for submission_id, result in results.items()
            if result["kind"] == "reserved"
        ]
        self.assertEqual(len(reserved), 1)
        self.assertEqual(
            ledger.authorize_launch(reserved[0])["attempt_id"], "attempt-001"
        )


class LastSlotTest(unittest.TestCase):
    def test_second_logical_request_is_blocked(self):
        ledger = SlotLedger(capacity=1)
        first = ledger.submit("logical-a", "sub-a", now=0.0)
        self.assertEqual(first["kind"], "reserved")
        second = ledger.submit("logical-b", "sub-b", now=0.0)
        self.assertEqual(second["kind"], "blocked")
        state = ledger.snapshot()
        self.assertEqual(state["counts"]["attempts"], 1)
        self.assertEqual(state["counts"]["active_reservations"], 1)
        self.assertEqual(state["counts"]["blocked_submissions"], 1)
        with self.assertRaises(ContentionError):
            ledger.authorize_launch("sub-b")

    def test_concurrent_contention_grants_one_reservation(self):
        ledger = SlotLedger(capacity=1)
        submissions = [
            {"logical_id": f"logical-{i}", "submission_id": f"sub-{i}", "now": 0.0}
            for i in range(8)
        ]
        results = concurrent_submits(ledger, submissions)
        kinds = sorted(result["kind"] for result in results.values())
        self.assertEqual(kinds, ["blocked"] * 7 + ["reserved"])
        state = ledger.snapshot()
        self.assertEqual(state["counts"]["attempts"], 1)
        self.assertEqual(state["counts"]["active_reservations"], 1)
        self.assertEqual(state["counts"]["blocked_submissions"], 7)


class InterruptionAndReleaseTest(unittest.TestCase):
    def _held_interruption(self, ledger):
        grant = ledger.submit("logical-a", "sub-a", now=0.0)
        ledger.authorize_launch("sub-a")
        ledger.record_launch("sub-a", actual_launches=1)
        ledger.mark_unresolved("sub-a", "receipt missing after interruption")
        return grant

    def test_elapsed_time_does_not_release_interrupted_slot(self):
        ledger = SlotLedger(capacity=1)
        self._held_interruption(ledger)
        self.assertEqual(ledger.release_expired(now=10_000.0), [])
        blocked = ledger.submit("logical-b", "sub-b", now=10_000.0)
        self.assertEqual(blocked["kind"], "blocked")
        state = ledger.snapshot()
        self.assertEqual(state["counts"]["unresolved_attempts"], 1)
        self.assertEqual(state["counts"]["active_reservations"], 1)
        self.assertEqual(state["expiry_checks"][-1]["released"], [])
        ledger.recover("sub-a", "quarantined after reconciliation", now=10_001.0)
        retried = ledger.submit("logical-b", "sub-b-retry", now=10_002.0)
        self.assertEqual(retried["kind"], "reserved")
        self.assertEqual(
            ledger.snapshot()["counts"]["unresolved_attempts"], 0
        )

    def test_completed_attempt_releases_the_slot(self):
        ledger = SlotLedger(capacity=1)
        ledger.submit("logical-a", "sub-a", now=0.0)
        ledger.authorize_launch("sub-a")
        ledger.record_launch("sub-a", actual_launches=1)
        ledger.complete("sub-a", "artifact verified", now=2.0)
        self.assertEqual(
            ledger.snapshot()["counts"]["active_reservations"], 0
        )
        second = ledger.submit("logical-b", "sub-b", now=3.0)
        self.assertEqual(second["kind"], "reserved")

    def test_persisted_snapshot_matches_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.json"
            ledger = SlotLedger(capacity=1, path=path)
            grant = ledger.submit("logical-a", "sub-a", now=0.0)
            self.assertEqual(grant["kind"], "reserved")
            ledger.release_expired(now=99.0)
            on_disk = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(on_disk, ledger.snapshot())
            self.assertEqual(on_disk["counts"]["active_reservations"], 1)


class GrantAndReleaseStateTest(unittest.TestCase):
    def test_grant_is_consumed_once(self):
        ledger = SlotLedger(capacity=1)
        ledger.submit("logical-a", "sub-a", now=0.0)
        ledger.authorize_launch("sub-a")
        with self.assertRaises(ContentionError):
            ledger.authorize_launch("sub-a")
        ledger.record_launch("sub-a", actual_launches=1)
        self.assertEqual(ledger.snapshot()["attempts"][0]["launches"], 1)

    def test_launch_cannot_be_recorded_without_grant(self):
        ledger = SlotLedger(capacity=1)
        ledger.submit("logical-a", "sub-a", now=0.0)
        with self.assertRaises(ContentionError):
            ledger.record_launch("sub-a", actual_launches=1)
        self.assertEqual(
            ledger.snapshot()["reservations"][0]["state"], "reserved"
        )

    def test_complete_requires_a_launched_attempt(self):
        ledger = SlotLedger(capacity=1)
        ledger.submit("logical-a", "sub-a", now=0.0)
        ledger.authorize_launch("sub-a")
        with self.assertRaises(ContentionError):
            ledger.complete("sub-a", "not launched", now=1.0)
        ledger.record_launch("sub-a", actual_launches=1)
        ledger.complete("sub-a", "completed", now=2.0)
        self.assertEqual(
            ledger.snapshot()["counts"]["active_reservations"], 0
        )

    def test_recover_requires_a_held_unresolved_attempt(self):
        ledger = SlotLedger(capacity=1)
        ledger.submit("logical-a", "sub-a", now=0.0)
        ledger.authorize_launch("sub-a")
        with self.assertRaises(ContentionError):
            ledger.recover("sub-a", "not unresolved", now=1.0)
        ledger.mark_unresolved("sub-a", "interrupted before launch record")
        with self.assertRaises(ContentionError):
            ledger.complete("sub-a", "cannot complete unresolved", now=2.0)
        ledger.recover("sub-a", "quarantined", now=3.0)
        state = ledger.snapshot()
        self.assertEqual(state["counts"]["unresolved_attempts"], 0)
        self.assertEqual(state["counts"]["active_reservations"], 0)

    def test_same_logical_request_can_be_resubmitted_after_release(self):
        ledger = SlotLedger(capacity=1)
        first = ledger.submit("logical-a", "sub-a", now=0.0)
        ledger.authorize_launch("sub-a")
        ledger.record_launch("sub-a", actual_launches=1)
        ledger.complete("sub-a", "completed", now=1.0)
        retried = ledger.submit("logical-a", "sub-a-2", now=2.0)
        self.assertEqual(retried["kind"], "reserved")
        self.assertNotEqual(
            retried["attempt"]["attempt_id"], first["attempt"]["attempt_id"]
        )
        self.assertEqual(ledger.snapshot()["counts"]["attempts"], 2)

    def test_reserved_attempt_can_be_cancelled_before_authorization(self):
        ledger = SlotLedger(capacity=1)
        first = ledger.submit("logical-a", "sub-a", now=0.0)
        self.assertEqual(first["kind"], "reserved")
        # Never authorized: no launch happened, so explicit cancel is safe.
        ledger.cancel("sub-a", "abandoned before launch", now=1.0)
        state = ledger.snapshot()
        self.assertEqual(state["counts"]["active_reservations"], 0)
        self.assertEqual(state["attempts"][0]["state"], "cancelled")
        retried = ledger.submit("logical-a", "sub-a-2", now=2.0)
        self.assertEqual(retried["kind"], "reserved")

    def test_cancel_is_rejected_after_authorization(self):
        ledger = SlotLedger(capacity=1)
        ledger.submit("logical-a", "sub-a", now=0.0)
        ledger.authorize_launch("sub-a")
        with self.assertRaises(ContentionError):
            ledger.cancel("sub-a", "too late to cancel", now=1.0)
        self.assertEqual(
            ledger.snapshot()["counts"]["active_reservations"], 1
        )


if __name__ == "__main__":
    unittest.main()
