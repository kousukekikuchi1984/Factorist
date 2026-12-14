"""Single-host reservation ledger for F10 contention scenarios.

The ledger only coordinates submissions and reservations; it never
launches anything. Callers must hold a reservation and pass
``authorize_launch`` before invoking the real Delegist CLI. Actual
launch counts are always read from the mock peer's launch log outside
the host.

A reservation is released only by an explicit terminal outcome
(``complete``, ``recover``, or a pre-authorization ``cancel``).
Elapsed time never releases a held reservation, because an interrupted
attempt may still have produced side effects that must be reconciled
first.
"""

import copy
import json
import threading
from pathlib import Path


class ContentionError(Exception):
    pass


class SlotLedger:
    def __init__(self, capacity=1, path=None):
        if capacity < 1:
            raise ValueError("capacity must be at least 1")
        self.capacity = capacity
        self.path = Path(path) if path is not None else None
        self._lock = threading.Lock()
        self._attempts = {}
        self._by_logical = {}
        self._reservations = {}
        self._active = set()
        self._blocked = []
        self._expiry_checks = []
        self._seq = 0
        with self._lock:
            self._persist_locked()

    def _state_locked(self):
        return {
            "capacity": self.capacity,
            "attempts": [
                copy.deepcopy(self._attempts[key]) for key in sorted(self._attempts)
            ],
            "reservations": [
                copy.deepcopy(self._reservations[key])
                for key in sorted(self._reservations)
            ],
            "blocked": copy.deepcopy(self._blocked),
            "expiry_checks": copy.deepcopy(self._expiry_checks),
            "counts": {
                "attempts": len(self._attempts),
                "unresolved_attempts": sum(
                    1
                    for attempt in self._attempts.values()
                    if attempt["state"] == "unresolved"
                ),
                "active_reservations": len(self._active),
                "blocked_submissions": len(self._blocked),
                "duplicate_submissions": sum(
                    attempt["duplicate_submissions"]
                    for attempt in self._attempts.values()
                ),
            },
        }

    def _persist_locked(self):
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(self._state_locked(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def snapshot(self):
        with self._lock:
            return self._state_locked()

    def _expire_locked(self, now):
        """Check for time-expired reservations; interrupted ones stay held."""
        released = []
        for reservation in self._reservations.values():
            if reservation["state"] == "held_unresolved":
                # An interrupted attempt may have produced side effects;
                # elapsed time must not release its slot.
                continue
            # In-flight and launched reservations are released explicitly
            # as well, never by a wall-clock lease.
        self._expiry_checks.append({"at": now, "released": released})
        return released

    def submit(self, logical_id, submission_id, now):
        """Submit one logical request; duplicates never reserve again."""
        with self._lock:
            self._expire_locked(now)
            existing_id = self._by_logical.get(logical_id)
            if existing_id is not None:
                attempt = self._attempts[existing_id]
                attempt["duplicate_submissions"] += 1
                attempt["duplicate_submission_ids"].append(submission_id)
                self._persist_locked()
                return {"kind": "duplicate", "attempt": copy.deepcopy(attempt)}
            if len(self._active) >= self.capacity:
                record = {
                    "logical_id": logical_id,
                    "submission_id": submission_id,
                    "at": now,
                    "reason": "last slot is reserved",
                }
                self._blocked.append(record)
                self._persist_locked()
                return {
                    "kind": "blocked",
                    "reason": record["reason"],
                    "submission_id": submission_id,
                }
            self._seq += 1
            attempt_id = f"attempt-{self._seq:03d}"
            reservation_id = f"reservation-{self._seq:03d}"
            attempt = {
                "attempt_id": attempt_id,
                "logical_id": logical_id,
                "submission_id": submission_id,
                "state": "reserved",
                "unresolved": False,
                "launches": 0,
                "reason": None,
                "duplicate_submissions": 0,
                "duplicate_submission_ids": [],
            }
            reservation = {
                "reservation_id": reservation_id,
                "attempt_id": attempt_id,
                "logical_id": logical_id,
                "submission_id": submission_id,
                "state": "reserved",
                "acquired_at": now,
                "released_at": None,
                "disposition": None,
            }
            self._attempts[attempt_id] = attempt
            self._by_logical[logical_id] = attempt_id
            self._reservations[reservation_id] = reservation
            self._active.add(reservation_id)
            self._persist_locked()
            return {
                "kind": "reserved",
                "attempt": copy.deepcopy(attempt),
                "reservation": copy.deepcopy(reservation),
            }

    def _reservation_for_locked(self, submission_id):
        for reservation in self._reservations.values():
            if reservation["submission_id"] == submission_id:
                return reservation
        raise ContentionError(
            f"submission {submission_id!r} has no reservation "
            "(duplicate or blocked submission)"
        )

    def authorize_launch(self, submission_id):
        """Consume the launch grant for this submission.

        A second call cannot reuse the same reservation, so one grant can
        authorize at most one Delegist invocation.
        """
        with self._lock:
            reservation = self._reservation_for_locked(submission_id)
            if reservation["state"] != "reserved":
                raise ContentionError(
                    f"submission {submission_id!r} cannot launch in state "
                    f"{reservation['state']!r}"
                )
            reservation["state"] = "authorized"
            self._persist_locked()
            return copy.deepcopy(reservation)

    def record_launch(self, submission_id, actual_launches):
        """Record the launch count observed outside the host.

        A launch is recordable only after its consumed grant, so a caller
        cannot skip the gate and still account for a launch.
        """
        with self._lock:
            reservation = self._reservation_for_locked(submission_id)
            if reservation["state"] != "authorized":
                raise ContentionError(
                    f"submission {submission_id!r} has no consumed launch grant "
                    f"(state {reservation['state']!r})"
                )
            attempt = self._attempts[reservation["attempt_id"]]
            reservation["state"] = "launched"
            attempt["state"] = "launched"
            attempt["launches"] = actual_launches
            self._persist_locked()
            return copy.deepcopy(reservation)

    def mark_unresolved(self, submission_id, reason):
        """Hold the slot after an interrupted or unknown attempt."""
        with self._lock:
            reservation = self._reservation_for_locked(submission_id)
            if reservation["state"] not in ("authorized", "launched"):
                raise ContentionError(
                    f"submission {submission_id!r} cannot become unresolved "
                    f"from {reservation['state']!r}"
                )
            attempt = self._attempts[reservation["attempt_id"]]
            reservation["state"] = "held_unresolved"
            attempt["state"] = "unresolved"
            attempt["unresolved"] = True
            attempt["reason"] = reason
            self._persist_locked()
            return copy.deepcopy(reservation)

    def release_expired(self, now):
        """Time-based expiry deliberately releases nothing.

        An interrupted attempt keeps its slot until the host reconciles
        its side effects and calls ``recover`` or ``complete``.
        """
        with self._lock:
            released = self._expire_locked(now)
            self._persist_locked()
            return released

    def _release_locked(self, submission_id, state, disposition, now, allowed_from):
        reservation = self._reservation_for_locked(submission_id)
        if reservation["state"] not in allowed_from:
            raise ContentionError(
                f"submission {submission_id!r} cannot become {state} from "
                f"{reservation['state']!r}"
            )
        attempt = self._attempts[reservation["attempt_id"]]
        reservation["state"] = "released"
        reservation["released_at"] = now
        reservation["disposition"] = disposition
        attempt["state"] = state
        attempt["unresolved"] = False
        self._active.discard(reservation["reservation_id"])
        # A terminal attempt is history; the same logical request may be
        # submitted again as a new attempt after the slot is free.
        self._by_logical.pop(reservation["logical_id"], None)
        self._persist_locked()
        return copy.deepcopy(reservation)

    def recover(self, submission_id, disposition, now):
        """Release only a held unresolved attempt after reconciliation."""
        with self._lock:
            return self._release_locked(
                submission_id,
                "recovered",
                disposition,
                now,
                allowed_from=("held_unresolved",),
            )

    def cancel(self, submission_id, disposition, now):
        """Abandon a reservation that was never authorized to launch.

        This is the explicit escape for a crash or admission failure
        between ``submit`` and ``authorize_launch``: no launch was
        authorized, so there are no side effects to reconcile. An
        authorized or launched attempt cannot be cancelled this way.
        """
        with self._lock:
            return self._release_locked(
                submission_id,
                "cancelled",
                disposition,
                now,
                allowed_from=("reserved",),
            )

    def complete(self, submission_id, disposition, now):
        """Release only a launched attempt that completed."""
        with self._lock:
            return self._release_locked(
                submission_id,
                "completed",
                disposition,
                now,
                allowed_from=("launched",),
            )
