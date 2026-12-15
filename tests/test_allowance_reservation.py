"""P12-G: shared-allowance reservation reference model (offline, test-only).

Implements the deterministic reference model specified in
docs/allowance-reservation.md. Not imported by the product
runtime. All policy values are invented; passing these tests
proves no production enforcement.
"""

import unittest


def _valid_amount(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


class ReferenceAllowance:
    """One shared allowance: pooled capacity, separate actor grants."""

    def __init__(self, denominator, hard_limit, warning, windows, unit="request"):
        if not _valid_amount(denominator):
            raise ValueError("denominator must be a non-negative int")
        if not _valid_amount(hard_limit) or not _valid_amount(warning):
            raise ValueError("thresholds must be non-negative ints")
        if warning > hard_limit:
            raise ValueError("warning threshold exceeds hard limit")
        self.denominator = denominator
        self.hard_limit = hard_limit
        self.warning = warning
        self.unit = unit
        # windows: ("fixed", [(start, end), ...]) epochs in seconds,
        # or ("rolling", anchor_epoch, duration_seconds).
        if windows[0] == "fixed":
            spans = windows[1]
            if not spans or not all(s < e for s, e in spans):
                raise ValueError("fixed windows must be non-empty [start, end) spans")
        elif windows[0] == "rolling":
            if not _valid_amount(windows[2]) or windows[2] == 0:
                raise ValueError("rolling duration must be a positive int")
        else:
            raise ValueError(f"unknown window kind {windows[0]!r}")
        self.windows = windows
        self.confirmed_by_window = {}
        self.reservations = {}
        self.paused = False
        self._seq = 0

    def window_index(self, now):
        kind = self.windows[0]
        if kind == "fixed":
            for index, (start, end) in enumerate(self.windows[1]):
                if start <= now < end:
                    return index
            raise ValueError(f"now {now} outside fixed windows")
        _, anchor, duration = self.windows
        if now < anchor:
            raise ValueError("now before rolling anchor")
        return (now - anchor) // duration

    def balances(self, now):
        index = self.window_index(now)
        confirmed = self.confirmed_by_window.get(index, 0)
        outstanding = sum(
            r["bound"]
            for r in self.reservations.values()
            if r["status"] in ("outstanding", "retained_unknown")
        )
        effects_unknown = any(
            r["status"] == "retained_unknown" for r in self.reservations.values()
        )
        per_actor_outstanding = {}
        for r in self.reservations.values():
            if r["status"] in ("outstanding", "retained_unknown"):
                per_actor_outstanding[r["actor"]] = (
                    per_actor_outstanding.get(r["actor"], 0) + r["bound"]
                )
        per_actor_confirmed = {}
        for r in self.reservations.values():
            if r["status"] == "settled" and r.get("settled_window") == index:
                per_actor_confirmed[r["actor"]] = (
                    per_actor_confirmed.get(r["actor"], 0) + r["actual"]
                )
        return {
            "window": index,
            "confirmed": confirmed,
            "outstanding": outstanding,
            "safe_remaining": self.denominator - confirmed - outstanding,
            # The proven upper bound is unknown while any effect is
            # unknown; nominal safe_remaining arithmetic is not a
            # bound anyone may dispatch against.
            "headroom": (
                None
                if effects_unknown
                else min(self.denominator, self.hard_limit) - confirmed - outstanding
            ),
            "effects_unknown": effects_unknown,
            "per_actor_outstanding": per_actor_outstanding,
            "per_actor_confirmed": per_actor_confirmed,
            "paused": self.paused,
        }

    def _result(self, now, outcome, reservation_id=None, **extra):
        return {
            "outcome": outcome,
            "reservation_id": reservation_id,
            **extra,
            "balances": self.balances(now),
        }

    def set_pause(self, paused, now):
        self.paused = bool(paused)
        return self._result(now, "paused_set" if paused else "pause_cleared")

    def reserve(self, actor, operation_id, max_bound, now, fallback_unbounded=False):
        existing = next(
            (r for r in self.reservations.values() if r["operation_id"] == operation_id),
            None,
        )
        if (
            existing is not None
            and type(max_bound) is int
            and existing["actor"] == actor
            and existing["bound"] == max_bound
            and existing.get("fallback_unbounded", False) == bool(fallback_unbounded)
        ):
            # Identical replay of a global operation id: returns the
            # original reservation (creating nothing, so pause /
            # unknown-effects / threshold gates for NEW work do not
            # apply), whatever its current lifecycle status.
            return self._result(
                now, "replayed", existing["id"],
                replayed=True, reservation_status=existing["status"],
            )
        balances = self.balances(now)
        if not _valid_amount(max_bound):
            return self._result(now, "unknown_maximum_cost")
        if fallback_unbounded:
            return self._result(now, "unbounded_fallback")
        if any(r["status"] == "retained_unknown" for r in self.reservations.values()):
            return self._result(now, "unknown_effects_outstanding")
        projected = balances["confirmed"] + balances["outstanding"] + max_bound
        if projected > self.hard_limit:
            return self._result(now, "hard_limit_exceeded", projected=projected)
        if projected > self.denominator:
            return self._result(now, "insufficient_capacity", projected=projected)
        if self.paused:
            return self._result(now, "paused")
        if existing is not None:
            return self._result(now, "duplicate_request_conflict")
        self._seq += 1
        rid = f"rsv-{self._seq}"
        self.reservations[rid] = {
            "id": rid,
            "actor": actor,
            "operation_id": operation_id,
            "bound": max_bound,
            "fallback_unbounded": bool(fallback_unbounded),
            "status": "outstanding",
        }
        warning = projected >= self.warning
        return self._result(
            now, "reserved_warning" if warning else "reserved", rid,
            projected=projected, warning=warning,
        )

    def _actor_denial(self, reservation, actor):
        if actor is not None and actor != reservation["actor"]:
            return "actor_mismatch"
        return None

    def settle(self, reservation_id, actual, now, actor=None):
        reservation = self.reservations.get(reservation_id)
        if reservation is None:
            return self._result(now, "unknown_reservation")
        mismatch = self._actor_denial(reservation, actor)
        if mismatch:
            return self._result(now, mismatch, reservation_id)
        if reservation["status"] == "settled":
            return self._result(now, "already_settled", reservation_id)
        if reservation["status"] == "released":
            return self._result(now, "reservation_released", reservation_id)
        if reservation["status"] == "retained_unknown":
            # resolve_unknown is the only exit from the retained state.
            return self._result(now, "retained_unknown", reservation_id)
        if not _valid_amount(actual):
            return self._result(now, "invalid_actual", reservation_id)
        return self._apply_settlement(reservation, actual, now)

    def _apply_settlement(self, reservation, actual, now):
        # Caller has validated state, actor, and amount; the window
        # lookup happens before any mutation so a bad `now` cannot
        # leave a reservation half-transitioned.
        index = self.window_index(now)
        self.confirmed_by_window[index] = self.confirmed_by_window.get(index, 0) + actual
        reservation["status"] = "settled"
        reservation["actual"] = actual
        reservation["settled_window"] = index
        reservation["overrun"] = actual > reservation["bound"]
        return self._result(
            now, "settled", reservation["id"],
            actual=actual, overrun=reservation["overrun"],
        )

    def resolve_unknown(self, reservation_id, actual, now, actor=None):
        reservation = self.reservations.get(reservation_id)
        if reservation is None:
            return self._result(now, "unknown_reservation", reservation_id)
        mismatch = self._actor_denial(reservation, actor)
        if mismatch:
            return self._result(now, mismatch, reservation_id)
        if reservation["status"] == "settled":
            return self._result(now, "already_settled", reservation_id)
        if reservation["status"] != "retained_unknown":
            return self._result(now, "not_retained_unknown", reservation_id)
        if not _valid_amount(actual):
            return self._result(now, "invalid_actual", reservation_id)
        # Explicit exit from the retained state, applied atomically.
        return self._apply_settlement(reservation, actual, now)

    def release(self, reservation_id, now, actor=None):
        reservation = self.reservations.get(reservation_id)
        if reservation is None:
            return self._result(now, "unknown_reservation")
        mismatch = self._actor_denial(reservation, actor)
        if mismatch:
            return self._result(now, mismatch, reservation_id)
        if reservation["status"] == "settled":
            return self._result(now, "already_settled", reservation_id)
        if reservation["status"] == "released":
            return self._result(now, "already_released", reservation_id)
        if reservation["status"] == "retained_unknown":
            return self._result(now, "unknown_effects_outstanding", reservation_id)
        reservation["status"] = "released"
        return self._result(now, "released", reservation_id)

    def mark_unknown(self, reservation_id, now, actor=None):
        reservation = self.reservations.get(reservation_id)
        if reservation is None:
            return self._result(now, "unknown_reservation", reservation_id)
        mismatch = self._actor_denial(reservation, actor)
        if mismatch:
            return self._result(now, mismatch, reservation_id)
        if reservation["status"] != "outstanding":
            return self._result(now, "invalid_transition", reservation_id)
        reservation["status"] = "retained_unknown"
        return self._result(now, "retained_unknown", reservation_id)


def fixed_windows():
    return ("fixed", [(0, 1000)])


class ThresholdBoundaryTest(unittest.TestCase):
    def test_below_at_and_above_warning_and_hard(self):
        ledger = ReferenceAllowance(1000, 500, 200, fixed_windows())
        r1 = ledger.reserve("actor-a", "op-1", 199, now=100)
        self.assertEqual(r1["outcome"], "reserved")
        self.assertEqual(ledger.settle(r1["reservation_id"], 199, now=110)["outcome"], "settled")
        # Exactly at warning (projected 200) warns but admits.
        r2 = ledger.reserve("actor-a", "op-2", 1, now=120)
        self.assertEqual(r2["outcome"], "reserved_warning")
        self.assertEqual(r2["projected"], 200)
        ledger.settle(r2["reservation_id"], 1, now=130)
        # Exactly at hard limit (projected 500) still admits.
        r3 = ledger.reserve("actor-a", "op-3", 300, now=140)
        self.assertEqual(r3["outcome"], "reserved_warning")
        self.assertEqual(r3["projected"], 500)
        ledger.settle(r3["reservation_id"], 300, now=150)
        # Above hard limit denies, balances unchanged.
        before = ledger.balances(160)
        denied = ledger.reserve("actor-a", "op-4", 1, now=160)
        self.assertEqual(denied["outcome"], "hard_limit_exceeded")
        self.assertEqual(ledger.balances(160), before)

    def test_single_operation_crossing_thresholds(self):
        ledger = ReferenceAllowance(1000, 500, 200, fixed_windows())
        crossing = ledger.reserve("actor-a", "op-cross", 250, now=100)
        self.assertEqual(crossing["outcome"], "reserved_warning")
        over = ledger.reserve("actor-b", "op-over", 501, now=110)
        self.assertEqual(over["outcome"], "hard_limit_exceeded")

    def test_insufficient_capacity_when_hard_above_denominator(self):
        ledger = ReferenceAllowance(100, 150, 50, fixed_windows())
        r = ledger.reserve("actor-a", "op-1", 80, now=100)
        ledger.settle(r["reservation_id"], 80, now=110)
        denied = ledger.reserve("actor-a", "op-2", 30, now=120)
        self.assertEqual(denied["outcome"], "insufficient_capacity")

    def test_unknown_maximum_and_unbounded_fallback(self):
        ledger = ReferenceAllowance(100, 100, 10, fixed_windows())
        unknown = ledger.reserve("actor-a", "op-u", None, now=100)
        self.assertEqual(unknown["outcome"], "unknown_maximum_cost")
        fallback = ledger.reserve("actor-a", "op-f", 10, now=100, fallback_unbounded=True)
        self.assertEqual(fallback["outcome"], "unbounded_fallback")
        # Nothing was reserved by either denial.
        self.assertEqual(ledger.balances(100)["outstanding"], 0)

    def test_pause_never_overrides_hard_limit(self):
        ledger = ReferenceAllowance(1000, 500, 200, fixed_windows())
        ledger.set_pause(True, now=90)
        over = ledger.reserve("actor-a", "op-over", 501, now=100)
        self.assertEqual(over["outcome"], "hard_limit_exceeded")
        under = ledger.reserve("actor-a", "op-under", 10, now=100)
        self.assertEqual(under["outcome"], "paused")
        ledger.set_pause(False, now=110)
        admitted = ledger.reserve("actor-a", "op-under", 10, now=110)
        self.assertEqual(admitted["outcome"], "reserved")

    def test_denial_precedence_combinations(self):
        ledger = ReferenceAllowance(1000, 100, 90, fixed_windows())
        # Unknown maximum cost outranks unbounded fallback.
        both = ledger.reserve("actor-a", "op-both", None, now=100, fallback_unbounded=True)
        self.assertEqual(both["outcome"], "unknown_maximum_cost")
        # Retained unknown effects outrank the hard limit.
        r = ledger.reserve("actor-a", "op-1", 10, now=100)
        ledger.mark_unknown(r["reservation_id"], now=110)
        over_hard = ledger.reserve("actor-b", "op-2", 500, now=120)
        self.assertEqual(over_hard["outcome"], "unknown_effects_outstanding")
        ledger.resolve_unknown(r["reservation_id"], 10, now=130)
        # Pause outranks a changed duplicate replay.
        ledger.set_pause(True, now=140)
        changed = ledger.reserve("actor-a", "op-1", 11, now=150)
        self.assertEqual(changed["outcome"], "paused")
        self.assertEqual(changed["balances"]["outstanding"], 0)

    def test_more_precedence_combinations(self):
        # Unbounded fallback outranks retained unknown effects.
        ledger = ReferenceAllowance(1000, 100, 90, fixed_windows())
        r = ledger.reserve("actor-a", "op-1", 10, now=100)
        ledger.mark_unknown(r["reservation_id"], now=110)
        fallback = ledger.reserve(
            "actor-b", "op-2", 10, now=120, fallback_unbounded=True
        )
        self.assertEqual(fallback["outcome"], "unbounded_fallback")
        ledger.resolve_unknown(r["reservation_id"], 10, now=130)
        # Hard limit outranks insufficient capacity (both exceeded).
        both_over = ledger.reserve("actor-a", "op-3", 2000, now=140)
        self.assertEqual(both_over["outcome"], "hard_limit_exceeded")
        # Insufficient capacity outranks pause (H > denominator).
        roomy = ReferenceAllowance(100, 150, 50, fixed_windows())
        roomy.set_pause(True, now=90)
        insufficient = roomy.reserve("actor-a", "op-1", 110, now=100)
        self.assertEqual(insufficient["outcome"], "insufficient_capacity")

    def test_actor_check_precedes_state_checks(self):
        # Order: existence -> actor -> lifecycle state.
        ledger = ReferenceAllowance(1000, 1000, 900, fixed_windows())
        r = ledger.reserve("actor-a", "op-1", 10, now=100)
        ledger.settle(r["reservation_id"], 10, now=110, actor="actor-a")
        mismatch = ledger.settle(r["reservation_id"], 10, now=120, actor="actor-b")
        self.assertEqual(mismatch["outcome"], "actor_mismatch")
        missing = ledger.settle("rsv-nope", 10, now=120, actor="actor-b")
        self.assertEqual(missing["outcome"], "unknown_reservation")

    def test_invalid_policy_rejected(self):
        with self.assertRaises(ValueError):
            ReferenceAllowance(100, 10, 20, fixed_windows())
        with self.assertRaises(ValueError):
            ReferenceAllowance(-1, 10, 5, fixed_windows())


class ReservationLifecycleTest(unittest.TestCase):
    def test_duplicate_replay_counts_once_and_conflict_denied(self):
        ledger = ReferenceAllowance(1000, 1000, 900, fixed_windows())
        first = ledger.reserve("actor-a", "op-dup", 10, now=100)
        replay = ledger.reserve("actor-a", "op-dup", 10, now=110)
        self.assertEqual(replay["outcome"], "replayed")
        self.assertEqual(replay["reservation_id"], first["reservation_id"])
        self.assertEqual(replay["balances"]["outstanding"], 10)
        conflict = ledger.reserve("actor-a", "op-dup", 11, now=120)
        self.assertEqual(conflict["outcome"], "duplicate_request_conflict")
        self.assertEqual(ledger.balances(120)["outstanding"], 10)

    def test_replay_identity_scope_and_lifecycle(self):
        ledger = ReferenceAllowance(1000, 1000, 900, fixed_windows())
        first = ledger.reserve("actor-a", "op-x", 10, now=100)
        # Different actor reusing a global operation id conflicts.
        other_actor = ledger.reserve("actor-b", "op-x", 10, now=110)
        self.assertEqual(other_actor["outcome"], "duplicate_request_conflict")
        # Fallback flag is part of request identity.
        other_fallback = ledger.reserve(
            "actor-a", "op-x", 10, now=120, fallback_unbounded=True
        )
        self.assertEqual(other_fallback["outcome"], "unbounded_fallback")
        # Replay while paused creates nothing and is not denied paused.
        ledger.set_pause(True, now=130)
        replay = ledger.reserve("actor-a", "op-x", 10, now=140)
        self.assertEqual(replay["outcome"], "replayed")
        self.assertEqual(replay["reservation_status"], "outstanding")
        self.assertEqual(replay["balances"]["outstanding"], 10)
        ledger.set_pause(False, now=150)
        ledger.settle(first["reservation_id"], 10, now=160, actor="actor-a")
        # Replay after settlement reports the settled original.
        after = ledger.reserve("actor-a", "op-x", 10, now=170)
        self.assertEqual(after["outcome"], "replayed")
        self.assertEqual(after["reservation_status"], "settled")
        self.assertEqual(after["balances"]["outstanding"], 0)
        self.assertEqual(after["balances"]["confirmed"], 10)

    def test_failed_resolution_leaves_reservation_retained(self):
        ledger = ReferenceAllowance(1000, 1000, 900, fixed_windows())
        r = ledger.reserve("actor-a", "op-1", 50, now=100)
        ledger.mark_unknown(r["reservation_id"], now=110, actor="actor-a")
        invalid = ledger.resolve_unknown(r["reservation_id"], -1, now=120, actor="actor-a")
        self.assertEqual(invalid["outcome"], "invalid_actual")
        self.assertEqual(ledger.reservations[r["reservation_id"]]["status"], "retained_unknown")
        with self.assertRaises(ValueError):
            ledger.resolve_unknown(r["reservation_id"], 10, now=5000, actor="actor-a")
        self.assertEqual(ledger.reservations[r["reservation_id"]]["status"], "retained_unknown")
        self.assertEqual(ledger.balances(130)["confirmed"], 0)

    def test_bool_and_float_bounds_do_not_replay_as_ints(self):
        ledger = ReferenceAllowance(1000, 1000, 900, fixed_windows())
        ledger.reserve("actor-a", "op-1", 1, now=100)
        as_bool = ledger.reserve("actor-a", "op-1", True, now=110)
        self.assertEqual(as_bool["outcome"], "unknown_maximum_cost")
        as_float = ledger.reserve("actor-a", "op-1", 1.0, now=120)
        self.assertEqual(as_float["outcome"], "unknown_maximum_cost")
        self.assertEqual(ledger.balances(130)["outstanding"], 1)

    def test_actor_ordering_applies_to_release_and_mark_unknown(self):
        ledger = ReferenceAllowance(1000, 1000, 900, fixed_windows())
        r = ledger.reserve("actor-a", "op-1", 10, now=100)
        ledger.settle(r["reservation_id"], 10, now=110, actor="actor-a")
        rel = ledger.release(r["reservation_id"], now=120, actor="actor-b")
        self.assertEqual(rel["outcome"], "actor_mismatch")
        mark = ledger.mark_unknown(r["reservation_id"], now=130, actor="actor-b")
        self.assertEqual(mark["outcome"], "actor_mismatch")

    def test_missing_reservation_ids_share_one_reason(self):
        ledger = ReferenceAllowance(100, 100, 90, fixed_windows())
        for outcome in (
            ledger.settle("rsv-nope", 1, now=100)["outcome"],
            ledger.release("rsv-nope", now=100)["outcome"],
            ledger.resolve_unknown("rsv-nope", 1, now=100)["outcome"],
            ledger.mark_unknown("rsv-nope", now=100)["outcome"],
        ):
            self.assertEqual(outcome, "unknown_reservation")

    def test_zero_bound_is_admissible_and_settles_zero(self):
        ledger = ReferenceAllowance(100, 100, 90, fixed_windows())
        r = ledger.reserve("actor-a", "op-zero", 0, now=100)
        self.assertEqual(r["outcome"], "reserved")
        settled = ledger.settle(r["reservation_id"], 0, now=110, actor="actor-a")
        self.assertEqual(settled["outcome"], "settled")
        self.assertEqual(settled["balances"]["confirmed"], 0)
        self.assertEqual(settled["balances"]["per_actor_confirmed"], {"actor-a": 0})

    def test_competing_reservations_shared_allowance_separate_grants(self):
        ledger = ReferenceAllowance(100, 100, 90, fixed_windows())
        a = ledger.reserve("actor-a", "op-a", 60, now=100)
        self.assertEqual(a["outcome"], "reserved")
        b = ledger.reserve("actor-b", "op-b", 60, now=110)
        self.assertEqual(b["outcome"], "hard_limit_exceeded")
        # Zero partial allocation on denial.
        self.assertEqual(b["balances"]["confirmed"], 0)
        self.assertEqual(b["balances"]["outstanding"], 60)
        self.assertEqual(b["balances"]["per_actor_outstanding"], {"actor-a": 60})
        ledger.settle(a["reservation_id"], 60, now=120)
        b2 = ledger.reserve("actor-b", "op-b2", 40, now=130)
        self.assertEqual(b2["outcome"], "reserved_warning")
        # Grants stay separate: settling A's grant moved only A's.
        self.assertEqual(ledger.reservations[a["reservation_id"]]["actor"], "actor-a")
        self.assertEqual(ledger.reservations[b2["reservation_id"]]["actor"], "actor-b")
        self.assertEqual(
            b2["balances"]["per_actor_confirmed"], {"actor-a": 60}
        )
        self.assertEqual(b2["balances"]["per_actor_outstanding"], {"actor-b": 40})
        # Another actor cannot settle/release someone else's grant.
        mismatch = ledger.settle(b2["reservation_id"], 40, now=140, actor="actor-a")
        self.assertEqual(mismatch["outcome"], "actor_mismatch")
        self.assertEqual(mismatch["balances"]["outstanding"], 40)

    def test_settlement_exactly_once_with_overrun_accounted(self):
        ledger = ReferenceAllowance(1000, 1000, 900, fixed_windows())
        r = ledger.reserve("actor-a", "op-1", 50, now=100)
        settled = ledger.settle(r["reservation_id"], 80, now=110)
        self.assertEqual(settled["outcome"], "settled")
        self.assertTrue(settled["overrun"])
        self.assertEqual(settled["balances"]["confirmed"], 80)
        again = ledger.settle(r["reservation_id"], 80, now=120)
        self.assertEqual(again["outcome"], "already_settled")
        self.assertEqual(again["balances"]["confirmed"], 80)

    def test_interruption_retains_reservation_and_blocks_work(self):
        ledger = ReferenceAllowance(1000, 1000, 900, fixed_windows())
        r = ledger.reserve("actor-a", "op-1", 50, now=100)
        held = ledger.mark_unknown(r["reservation_id"], now=110)
        self.assertEqual(held["outcome"], "retained_unknown")
        # While retained, the proven upper bound is unknown.
        retained_balances = held["balances"]
        self.assertTrue(retained_balances["effects_unknown"])
        self.assertIsNone(retained_balances["headroom"])
        self.assertEqual(retained_balances["outstanding"], 50)
        self.assertEqual(
            retained_balances["per_actor_outstanding"], {"actor-a": 50}
        )
        blocked = ledger.reserve("actor-b", "op-2", 1, now=120)
        self.assertEqual(blocked["outcome"], "unknown_effects_outstanding")
        self.assertEqual(blocked["balances"]["outstanding"], 50)
        # Direct settle is not an exit from the retained state.
        direct = ledger.settle(r["reservation_id"], 45, now=125, actor="actor-a")
        self.assertEqual(direct["outcome"], "retained_unknown")
        self.assertEqual(direct["balances"]["confirmed"], 0)
        # Release cannot bypass the unknown state.
        rel = ledger.release(r["reservation_id"], now=130)
        self.assertEqual(rel["outcome"], "unknown_effects_outstanding")
        resolved = ledger.resolve_unknown(r["reservation_id"], 45, now=140)
        self.assertEqual(resolved["outcome"], "settled")
        self.assertEqual(resolved["balances"]["confirmed"], 45)
        self.assertEqual(resolved["balances"]["outstanding"], 0)
        # Exactly once: a second resolution is already_settled.
        again = ledger.resolve_unknown(r["reservation_id"], 45, now=150)
        self.assertEqual(again["outcome"], "already_settled")
        resumed = ledger.reserve("actor-b", "op-2", 1, now=160)
        self.assertEqual(resumed["outcome"], "reserved")

    def test_release_frees_capacity(self):
        ledger = ReferenceAllowance(100, 100, 90, fixed_windows())
        r = ledger.reserve("actor-a", "op-1", 90, now=100)
        released = ledger.release(r["reservation_id"], now=110)
        self.assertEqual(released["outcome"], "released")
        self.assertEqual(released["balances"]["outstanding"], 0)
        again = ledger.release(r["reservation_id"], now=120)
        self.assertEqual(again["outcome"], "already_released")


class RolloverTest(unittest.TestCase):
    def test_fixed_rollover_carries_outstanding_not_reset(self):
        windows = ("fixed", [(0, 100), (100, 200), (200, 300)])
        ledger = ReferenceAllowance(1000, 1000, 900, windows)
        r = ledger.reserve("actor-a", "op-1", 300, now=50)
        self.assertEqual(r["outcome"], "reserved")
        # Rollover: confirmed resets, outstanding carries over.
        balances = ledger.balances(150)
        self.assertEqual(balances["window"], 1)
        self.assertEqual(balances["confirmed"], 0)
        self.assertEqual(balances["outstanding"], 300)
        # New work projects against the carried reservation.
        r2 = ledger.reserve("actor-b", "op-2", 100, now=150)
        self.assertEqual(r2["projected"], 400)
        # Settling the carried reservation credits the current window.
        settled = ledger.settle(r["reservation_id"], 250, now=160)
        self.assertEqual(settled["balances"]["confirmed"], 250)
        self.assertEqual(settled["balances"]["outstanding"], 100)

    def test_fixed_window_half_open_boundaries(self):
        windows = ("fixed", [(0, 100), (100, 200)])
        ledger = ReferenceAllowance(100, 100, 90, windows)
        self.assertEqual(ledger.window_index(99), 0)
        self.assertEqual(ledger.window_index(100), 1)

    def test_rolling_rollover_carries_outstanding(self):
        ledger = ReferenceAllowance(1000, 1000, 900, ("rolling", 0, 100))
        r = ledger.reserve("actor-a", "op-1", 300, now=50)
        self.assertEqual(r["balances"]["window"], 0)
        balances = ledger.balances(150)
        self.assertEqual(balances["window"], 1)
        self.assertEqual(balances["confirmed"], 0)
        self.assertEqual(balances["outstanding"], 300)

    def test_rolling_window_index(self):
        ledger = ReferenceAllowance(100, 100, 90, ("rolling", 0, 100))
        self.assertEqual(ledger.window_index(250), 2)
        r = ledger.reserve("actor-a", "op-1", 10, now=250)
        self.assertEqual(r["outcome"], "reserved")
        self.assertEqual(r["balances"]["window"], 2)


if __name__ == "__main__":
    unittest.main()
