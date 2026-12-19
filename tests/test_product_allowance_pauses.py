"""P12-RM05: owner-controlled threshold pauses, latched and resumable.

Offline tests over synthetic principals only. Warning-only
policies warn without pausing; pause_on_threshold latches the
reached window durably (surviving smaller requests and
restart) until an authorized resume clears it. Resume never
creates a retry, overrides hard limits, or clears product
pauses; dispatch serializes against pause/resume/settlement
claims. Exact-arithmetic boundaries are pinned.
"""

import copy
import hashlib
import json
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.approvals import compute_plan_digests  # noqa: E402
from factorist.store import AdmissionDenied, Forbidden, RequestStore  # noqa: E402
from test_product_verification import FIXTURE, NOW, VerificationTestCase, patched_validator  # noqa: E402

KEY = "allowance:synthetic-shared-001"
WINDOW = {"kind": "fixed", "start": "2025-01-01T00:00:00Z", "end": "2030-01-01T00:00:00Z"}
WINDOW_KEY = "1735689600:1893456000"


class AllowancePauseTest(VerificationTestCase):
    def setUp(self):
        super().setUp()
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        doc["principals"].append(
            {
                "external_id": "os:owner",
                "principal_id": "owner",
                "kind": "human",
                "grant_id": "grant-owner",
                "operations": ["read_request", "set_pause"],
                "products": ["factorist"],
                "expires_at": "2030-01-01T00:00:00Z",
                "revoked": False,
            }
        )
        # NB: the fixture already grants olga set_pause; the
        # unauthorized-resume case below therefore uses rhea.
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")
        self._rev_counter = 0
        first = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(first["state"], "completed", first)
        self.execution.reconcile(
            self.actor("os:olga"), "cmd-reconcile-w1-prelude-rm05",
            first["attempt_id"], "accept_outcome", NOW,
        )

    def _semantic(self, policy):
        return {
            "request_id": "R1",
            "product_id": "factorist",
            "mode": "supervised",
            "requirements": ["Compact display"],
            "specification_refs": [
                {
                    "source_id": "manifest-rule",
                    "revision": 1,
                    "digest": hashlib.sha256(b"rule").hexdigest(),
                }
            ],
            "criteria": ["summary stable"],
            "target": {
                "repo": "factorist",
                "base_commit": self.base_commit,
                "allowed_paths": ["scripts/validate_manifest.py"],
            },
            "budget": {"cap": "25", "currency": "USD"},
            "work_items": [
                {"work_id": "W1", "title": "Implement", "depends_on": []},
                {"work_id": "W2", "title": "Follow-up", "depends_on": ["W1"]},
            ],
            "allowance_policy": policy,
        }

    def _policy(self, pause=False, warning=80, hard=1000):
        plain = self._semantic({})
        plain.pop("allowance_policy")
        budget_digest = compute_plan_digests(plain)["budget_digest"]
        return {
            "mode": "windowed",
            "allowance_key": KEY,
            "sharing": "shared",
            "scope_id": "scope:factorist",
            "unit": "request",
            "denominator": 1000,
            "currency": "USD",
            "window": WINDOW,
            "enforcement": "provider_enforced",
            "evidence_source": "provider_entitlement",
            "fallback_unbounded": False,
            "warning_threshold": warning,
            "hard_limit": hard,
            "pause_on_threshold": pause,
            "budget_revision_digest": budget_digest,
        }

    def _evidence(self, value=0):
        return {
            "status": "measured",
            "value": value,
            "unit": "request",
            "coverage": "whole_attempt",
            "source_kind": "provider_entitlement",
            "observed_at": "2025-12-31T00:00:00Z",
            "expires_at": "2027-01-01T00:00:00Z",
            "other_consumption": 0,
        }

    def _amend_and_approve(self, policy):
        self._rev_counter += 1
        n = self._rev_counter
        amended = self.approvals.amend_plan(
            self.actor("os:carol"), f"cmd-amend-rm05-{n}",
            {"plan_id": self.plan_id, **self._semantic(policy)}, NOW,
        )
        plan_id = amended["plan_id"]
        self.plan_id = plan_id
        self.approvals.approve_requirement(
            self.actor("os:paula"), f"cmd-req-rm05-{n}", plan_id, NOW
        )
        self.approvals.approve_plan(
            self.actor("os:leo"), f"cmd-planok-rm05-{n}", plan_id, NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), f"cmd-run-w1-rm05-{n}", plan_id, "W1", NOW
        )
        self.approvals.record_work_pass(
            self.actor("os:olga"), f"cmd-pass-w1-rm05-{n}", plan_id, "W1", NOW
        )
        self.approvals.approve_run(
            self.actor("os:olga"), f"cmd-run-w2-rm05-{n}", plan_id, "W2", NOW
        )
        return plan_id

    def _admit(self, command_id="cmd-admit-rm05", operation_id="op-rm05-1", max_bound=80, work_id="W2"):
        return self.admission.admit(
            self.actor("os:olga"), command_id,
            {
                "request_id": "R1",
                "plan_id": self.plan_id,
                "work_id": work_id,
                "product_id": "factorist",
                "required_account": "acct",
                "allocist_input": copy.deepcopy(FIXTURE),
                "allowance_evidence": self._evidence(),
                "allowance_operation": {"operation_id": operation_id, "max_bound": max_bound, "request_bound": 100},
            },
            NOW,
        )

    def test_below_equal_above_threshold(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        # Below: admits.
        below = self._admit(command_id="cmd-rm05-below", operation_id="op-below", max_bound=79)
        self.assertTrue(below["admitted"], below)
        self.assertEqual(self.store.latched_windows(KEY), set())
        # Release the slot by settling the below-threshold bound
        # partially? Settlements are final; instead use a second
        # plan revision flow: settle fully to free capacity math
        # contribution from outstanding (confirmed still counts).
        self.store.settle_allowance_reservation(
            self.actor("os:olga"), KEY, "op-below", 0, NOW, window_key=WINDOW_KEY
        )
        # Equal: reaches threshold -> denied + latched.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(command_id="cmd-rm05-equal", operation_id="op-equal", max_bound=80)
        self.assertEqual(ctx.exception.fields["reason"], "threshold_pause")
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})
        # Above (smaller follow-up) is latched-denied, not re-evaluated.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(command_id="cmd-rm05-above", operation_id="op-above", max_bound=10)
        self.assertEqual(ctx.exception.fields["reason"], "threshold_pause_latched")

    def test_warning_only_never_latches(self):
        self._amend_and_approve(self._policy(pause=False, warning=80))
        outcome = self._admit(max_bound=80)
        self.assertTrue(outcome["admitted"], outcome)
        self.assertTrue(outcome.get("allowance_warning"))
        self.assertEqual(self.store.latched_windows(KEY), set())

    def test_authorized_resume_clears_latch_and_replay(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        with self.assertRaises(AdmissionDenied):
            self._admit(max_bound=80)
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})
        # Unauthorized resume (rhea lacks set_pause) denied.
        with self.assertRaises(Forbidden):
            self.store.resume_allowance(
                self.actor("os:rhea"), "cmd-resume-unauth", KEY, NOW, reason="try"
            )
        # Owner resume clears; identical replay reports replayed.
        resumed = self.store.resume_allowance(
            self.actor("os:owner"), "cmd-resume-rm05", KEY, NOW,
            reason="Exposure reviewed; cleared to re-evaluate",
        )
        self.assertEqual(resumed["cleared"], [WINDOW_KEY])
        self.assertEqual(self.store.latched_windows(KEY), set())
        replayed = self.store.resume_allowance(
            self.actor("os:owner"), "cmd-resume-rm05", KEY, NOW,
            reason="Exposure reviewed; cleared to re-evaluate",
        )
        self.assertTrue(replayed.get("replayed"), replayed)
        # After resume a fitting bound admits (no retry created
        # for the denied operation: its admission still absent).
        outcome = self._admit(command_id="cmd-rm05-after-resume", operation_id="op-after", max_bound=10)
        self.assertTrue(outcome["admitted"], outcome)

    def test_resume_then_exceeded_threshold_relatches(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        with self.assertRaises(AdmissionDenied):
            self._admit(max_bound=80)
        self.store.resume_allowance(
            self.actor("os:owner"), "cmd-resume-relatch", KEY, NOW,
            reason="Exposure reviewed",
        )
        # Resume does not bypass a still-exceeded threshold: the
        # next crossing admission denies and re-latches.
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(command_id="cmd-rm05-relatch", operation_id="op-relatch", max_bound=80)
        self.assertEqual(ctx.exception.fields["reason"], "threshold_pause")
        self.assertEqual(self.store.latched_windows(KEY), {WINDOW_KEY})
        # Audit: the resume fact carries only digest/reason metadata.
        facts = self.store._conn.execute(
            "SELECT kind, reason FROM facts WHERE kind = 'allowance_resumed'"
        ).fetchall()
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0][1], "Exposure reviewed")
        # No launches happened for any denied admission above
        # (prelude execute is the only launch).
        self.assertEqual(self.fake.calls, 1)

    def test_resume_reason_required_and_scoped(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        with self.assertRaises(AdmissionDenied):
            self._admit(max_bound=80)
        with self.assertRaises(AdmissionDenied) as ctx:
            self.store.resume_allowance(
                self.actor("os:owner"), "cmd-resume-noreason", KEY, NOW, reason=" "
            )
        self.assertEqual(
            ctx.exception.fields["reason"], "allowance_resume_reason_missing"
        )
        # Reason is digest-bound: same command id, different reason.
        self.store.resume_allowance(
            self.actor("os:owner"), "cmd-resume-reasonbind", KEY, NOW,
            reason="First reason",
        )
        from factorist.store import ChangedPayload

        with self.assertRaises(ChangedPayload):
            self.store.resume_allowance(
                self.actor("os:owner"), "cmd-resume-reasonbind", KEY, NOW,
                reason="Different reason",
            )

    def test_dispatch_gate_latches_with_product_scope(self):
        # Admission below threshold (70 + external 0 < 80), then a
        # raw second outstanding row pushes the gate projection to
        # the threshold: gate denies threshold_pause and latches
        # with the admission's product scope.
        self._amend_and_approve(self._policy(pause=True, warning=80))
        outcome = self._admit(max_bound=70)
        self.assertTrue(outcome["admitted"], outcome)
        reservation = self.store.get_allowance_reservation(KEY, "op-rm05-1")
        self.store._conn.execute(
            "INSERT INTO allowance_reservations (reservation_id, admission_id,"
            " operation_id, allowance_key, actor_id, grant_id, budget_digest, unit,"
            " denominator, windows_json, window_key, max_bound, state, created_at,"
            " updated_at) VALUES ('rsv-gate-rm05', 'adm-gate-rm05', 'op-gate-rm05',"
            " ?, 'olga', 'grant-olga', ?, 'request', 1000, ?, ?, 20, 'outstanding', ?, ?)",
            (
                KEY,
                reservation["budget_digest"],
                reservation["windows_json"],
                reservation["window_key"],
                NOW, NOW,
            ),
        )
        self.store._conn.commit()
        gate = self.store.allowance_dispatch_gate(
            self.actor("os:olga"), outcome["admission_id"]
        )
        self.assertEqual(gate["outcome"], "deny", gate)
        self.assertEqual(gate["reason"], "threshold_pause", gate)
        latches = self.store.list_allowance_latches(KEY)
        self.assertEqual(len(latches), 1)
        self.assertEqual(latches[0]["product_id"], "factorist")
        # Second gate call now reports the latch.
        gate2 = self.store.allowance_dispatch_gate(
            self.actor("os:olga"), outcome["admission_id"]
        )
        self.assertEqual(gate2["reason"], "threshold_pause_latched", gate2)

    def test_cli_resume_allowance(self):
        import os
        import subprocess

        self._amend_and_approve(self._policy(pause=True, warning=80))
        with self.assertRaises(AdmissionDenied):
            self._admit(max_bound=80)
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        result = subprocess.run(
            [
                sys.executable, "-m", "factorist",
                "--db", str(self.db), "--mapping", str(self.mapping_path),
                "--external-id", "os:owner",
                "resume-allowance", "--command-id", "cmd-resume-cli-rm05",
                "--allowance-key", KEY, "--reason", "CLI resume check",
            ],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["cleared"], [WINDOW_KEY])
        self.assertEqual(self.store.latched_windows(KEY), set())

    def test_latch_survives_restart(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        with self.assertRaises(AdmissionDenied):
            self._admit(max_bound=80)
        self.store.close()
        reopened = RequestStore(self.db)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.latched_windows(KEY), {WINDOW_KEY})
        # Real admission against the reopened store still denies.
        from factorist.admission import AdmissionService

        service = AdmissionService(
            reopened, self.admission.allocist, self.admission.catalog,
            max_snapshot_age_seconds=3600,
        )
        with self.assertRaises(AdmissionDenied) as ctx:
            service.admit(
                self.actor("os:olga"), "cmd-rm05-restart",
                {
                    "request_id": "R1",
                    "plan_id": self.plan_id,
                    "work_id": "W2",
                    "product_id": "factorist",
                    "required_account": "acct",
                    "allocist_input": copy.deepcopy(FIXTURE),
                    "allowance_evidence": self._evidence(),
                    "allowance_operation": {"operation_id": "op-restart", "max_bound": 1, "request_bound": 100},
                },
                NOW,
            )
        self.assertEqual(ctx.exception.fields["reason"], "threshold_pause_latched")

    def test_hard_cap_preserved_after_resume(self):
        self._amend_and_approve(self._policy(pause=True, warning=80, hard=90))
        with self.assertRaises(AdmissionDenied):
            self._admit(max_bound=80)  # latches at threshold
        self.store.resume_allowance(
            self.actor("os:owner"), "cmd-resume-hard", KEY, NOW,
            reason="Reviewed exposure",
        )
        with self.assertRaises(AdmissionDenied) as ctx:
            self._admit(command_id="cmd-rm05-hard", operation_id="op-hard", max_bound=95)
        self.assertEqual(ctx.exception.fields["reason"], "hard_limit_exceeded")

    def test_concurrent_claims_serialize_one_latches(self):
        self._amend_and_approve(self._policy(pause=True, warning=80))
        outcomes = []
        barrier = threading.Barrier(2)

        def claim(command_id, operation_id):
            store = RequestStore(self.db)
            try:
                from factorist.admission import AdmissionService
                from factorist.store import load_mapping, resolve_principal
                from test_product_verification import CATALOG

                actor = resolve_principal(load_mapping(self.mapping_path), "os:olga")
                service = AdmissionService(
                    store, self.admission.allocist, CATALOG,
                    max_snapshot_age_seconds=3600,
                )
                payload = {
                    "request_id": "R1",
                    "plan_id": self.plan_id,
                    "work_id": "W2",
                    "product_id": "factorist",
                    "required_account": "acct",
                    "allocist_input": copy.deepcopy(FIXTURE),
                    "allowance_evidence": self._evidence(),
                    "allowance_operation": {"operation_id": operation_id, "max_bound": 80, "request_bound": 100},
                }
                barrier.wait(timeout=10)
                result = service.admit(actor, command_id, payload, NOW)
                outcomes.append(("admitted", result.get("admitted"), result.get("reason")))
            except AdmissionDenied as exc:
                outcomes.append(("denied", exc.fields.get("reason")))
            except Exception as exc:  # noqa: BLE001
                outcomes.append(("error", type(exc).__name__))
            finally:
                store.close()

        threads = [
            threading.Thread(target=claim, args=("cmd-race-rm05-a", "op-race-a")),
            threading.Thread(target=claim, args=("cmd-race-rm05-b", "op-race-b")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        # Both operations project to the threshold: neither may
        # silently cross uninterruptibly — at most the latch is
        # set and admissions are denied with stable reasons.
        for kind, *rest in outcomes:
            self.assertIn(kind, ("admitted", "denied"), outcomes)
            if kind == "denied":
                self.assertIn(rest[0], ("threshold_pause", "threshold_pause_latched", "insufficient_capacity", "slot_conflict", "duplicate_request"), outcomes)
        self.assertIn(WINDOW_KEY, self.store.latched_windows(KEY))


if __name__ == "__main__":
    unittest.main()
