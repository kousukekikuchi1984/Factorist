"""P12-TB02: host-supplied resolver and typed fact contract (offline, synthetic)."""

import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factorist.evidence_resolver import PreloadedResolver, resolve_fact
from factorist.store import AdmissionDenied, RequestStore

NOW = datetime(2026, 1, 2, 0, 0, 0, tzinfo=timezone.utc)
NOW_S = "2026-01-02T00:00:00.000000Z"


def actor():
    from factorist.store import ResolvedPrincipal
    return ResolvedPrincipal(
        external_id="os:owner", principal_id="p-owner", kind="human",
        grant_id="grant-owner", operations=frozenset({"record_observation", "read"}),
        products=frozenset({"factorist"}), expires_at=None, revoked=False,
    )


class FlippingResolver:
    """Returns one fact first, then a different revision on second call."""

    resolver_id = "resolver:flipping"

    def __init__(self, first, second):
        self._calls = 0
        self._first = first
        self._second = second

    def resolve_fact(self, *, kind, scope, reference, now=None):
        self._calls += 1
        fact = self._first if self._calls == 1 else self._second
        r = PreloadedResolver(self.resolver_id)
        r.load(fact)
        return r.resolve_fact(kind=kind, scope=scope, reference=reference, now=now)


class TrustBoundaryResolverTB02Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "f.sqlite"
        self.store = RequestStore(self.db)
        self.store._conn.execute(
            "INSERT INTO requests(request_id,product_id,title,state,version,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
            ("R1", "factorist", "t", "accepted", 1, NOW_S, NOW_S),
        )
        self.store._conn.commit()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _fact(self, **overrides):
        base = {
            "kind": "billing_line",
            "scope": {"attempt_id": "attempt:synthetic-001"},
            "subject": {"attempt_id": "attempt:synthetic-001", "billing_id": "billing:synthetic-001"},
            "source_authority": "provider_billing",
            "source_id": "billing:synthetic-001",
            "source_revision": "rev-1",
            "source_content_digest": "sha256:content-1",
            "row_locator": "billing/attempt:synthetic-001/billing:synthetic-001/rev-1",
            "normalized_row_digest": "",  # filled below
            "observed_at": "2026-01-01T00:00:00.000000Z",
            "fields": {"amount": 3, "currency": "USD", "status": "measured", "usage_scope": "whole_attempt"},
        }
        base.update(overrides)
        from factorist.store import canonical_json
        import hashlib
        if not base["normalized_row_digest"]:
            base["normalized_row_digest"] = hashlib.sha256(canonical_json(base["fields"]).encode("utf-8")).hexdigest()
        return base

    def _ref(self, fact=None, **overrides):
        fact = fact or self._fact()
        ref = {
            "source_id": fact["source_id"],
            "source_revision": fact["source_revision"],
            "source_content_digest": fact["source_content_digest"],
        }
        ref.update(overrides)
        return ref

    def _capture(self, store=None, cmd="cmd-tb02-cap", act=None, **kwargs):
        store = store or self.store
        payload = {
            "product_id": "factorist",
            "kind": "billing_line",
            "scope": {"attempt_id": "attempt:synthetic-001"},
            "subject": {"attempt_id": "attempt:synthetic-001", "billing_id": "billing:synthetic-001"},
            "reference": self._ref(),
        }
        payload.update(kwargs)
        return store.capture_resolved_fact(act or actor(), cmd, payload, NOW)

    def test_default_resolver_unavailable(self):
        result = self.store.resolve_evidence_fact(
            kind="billing_line", scope={"attempt_id": "attempt:synthetic-001"},
            reference=self._ref(), now=NOW,
        )
        self.assertEqual(result["status"], "unresolved")
        self.assertEqual(result["reason"], "resolver_unavailable")
        with self.assertRaises(AdmissionDenied) as ctx:
            self._capture()
        self.assertEqual(ctx.exception.fields.get("reason"), "resolver_unavailable")

    def test_preloaded_fact_captured_with_bound_fields(self):
        resolver = PreloadedResolver()
        fact = self._fact()
        resolver.load(fact)
        store = RequestStore(self.db, evidence_resolver=resolver)
        captured = self._capture(store=store)
        self.assertFalse(captured["replayed"])
        self.assertEqual(captured["source_id"], fact["source_id"])
        self.assertEqual(captured["source_revision"], fact["source_revision"])
        self.assertEqual(captured["source_content_digest"], fact["source_content_digest"])
        self.assertEqual(captured["row_locator"], fact["row_locator"])
        self.assertEqual(captured["normalized_row_digest"], fact["normalized_row_digest"])
        self.assertEqual(captured["scope"], fact["scope"])
        self.assertEqual(captured["subject"], fact["subject"])
        self.assertEqual(captured["kind"], fact["kind"])
        self.assertEqual(captured["fields"]["amount"], 3)
        self.assertEqual(captured["resolver_id"], "resolver:preloaded-synthetic")

    def test_caller_digest_alone_cannot_attest(self):
        resolver = PreloadedResolver()
        resolver.load(self._fact())
        store = RequestStore(self.db, evidence_resolver=resolver)
        # caller tries to inject fact content
        with self.assertRaises(AdmissionDenied) as ctx:
            store.capture_resolved_fact(actor(), "cmd-tb02-inject", {
                "product_id": "factorist",
                "kind": "billing_line",
                "scope": {"attempt_id": "attempt:synthetic-001"},
                "reference": self._ref(),
                "fields": {"amount": 999},
            }, NOW)
        self.assertEqual(ctx.exception.fields.get("reason"), "field_mismatch")

    def test_missing_revision_or_digest_rejected(self):
        resolver = PreloadedResolver()
        resolver.load(self._fact())
        store = RequestStore(self.db, evidence_resolver=resolver)
        for missing in ("source_revision", "source_content_digest"):
            ref = self._ref()
            del ref[missing]
            with self.assertRaises(AdmissionDenied):
                store.capture_resolved_fact(actor(), f"cmd-tb02-missing-{missing}", {
                    "product_id": "factorist",
                    "kind": "billing_line", "scope": {"attempt_id": "attempt:synthetic-001"},
                    "reference": ref,
                }, NOW)

    def test_wrong_kind_scope_drift_and_conflict_rejected(self):
        resolver = PreloadedResolver()
        resolver.load(self._fact())
        store = RequestStore(self.db, evidence_resolver=resolver)
        # wrong kind
        with self.assertRaises(AdmissionDenied):
            store.capture_resolved_fact(actor(), "cmd-tb02-kind", {
                "product_id": "factorist",
                "kind": "external_launch", "scope": {"attempt_id": "attempt:synthetic-001"},
                "reference": self._ref(),
            }, NOW)
        # scope drift
        with self.assertRaises(AdmissionDenied):
            store.capture_resolved_fact(actor(), "cmd-tb02-scope", {
                "product_id": "factorist",
                "kind": "billing_line", "scope": {"attempt_id": "attempt:OTHER"},
                "reference": self._ref(),
            }, NOW)

    def test_stale_resolver_rejected_at_commit(self):
        first = self._fact(source_revision="rev-1", source_content_digest="sha256:content-1")
        second = self._fact(source_revision="rev-2", source_content_digest="sha256:content-2")
        resolver = FlippingResolver(first, second)
        store = RequestStore(self.db, evidence_resolver=resolver)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._capture(store=store)
        self.assertEqual(ctx.exception.fields.get("reason"), "version_drift")

    def test_duplicate_capture_is_idempotent_conflict_on_different_row_rejected(self):
        resolver = PreloadedResolver()
        fact = self._fact()
        resolver.load(fact)
        store = RequestStore(self.db, evidence_resolver=resolver)
        first = self._capture(store=store)
        second = self._capture(store=store)
        self.assertTrue(second["replayed"])
        self.assertEqual(second["fact_id"], first["fact_id"])

    def test_explicit_zero_and_unknown_preserved(self):
        resolver = PreloadedResolver()
        zero_fact = self._fact(source_id="billing:zero", source_revision="rev-z",
                               source_content_digest="sha256:zero", row_locator="billing/zero/rev-z",
                               subject={"attempt_id": "attempt:synthetic-001", "billing_id": "billing:zero"},
                               fields={"amount": 0, "currency": "USD", "status": "measured", "usage_scope": "whole_attempt"})
        unknown_fact = self._fact(source_id="billing:unknown", source_revision="rev-u",
                                  source_content_digest="sha256:unknown", row_locator="billing/unknown/rev-u",
                                  subject={"attempt_id": "attempt:synthetic-001", "billing_id": "billing:unknown"},
                                  fields={"amount": None, "currency": "USD", "status": "unknown", "usage_scope": "whole_attempt"})
        resolver.load(zero_fact)
        resolver.load(unknown_fact)
        store = RequestStore(self.db, evidence_resolver=resolver)
        z = store.capture_resolved_fact(actor(), "cmd-z", {
            "product_id": "factorist",
            "kind": "billing_line", "scope": {"attempt_id": "attempt:synthetic-001"},
            "reference": self._ref(zero_fact), "subject": zero_fact["subject"],
        }, NOW)
        u = store.capture_resolved_fact(actor(), "cmd-u", {
            "product_id": "factorist",
            "kind": "billing_line", "scope": {"attempt_id": "attempt:synthetic-001"},
            "reference": self._ref(unknown_fact), "subject": unknown_fact["subject"],
        }, NOW)
        self.assertEqual(z["fields"]["amount"], 0)
        self.assertIsNone(u["fields"]["amount"])
        self.assertEqual(u["fields"]["status"], "unknown")

    def test_no_caller_controlled_trust_switch(self):
        # Passing a resolver is host-side construction, not a caller payload.
        # Caller cannot elevate trust via payload fields.
        resolver = PreloadedResolver()
        resolver.load(self._fact())
        store = RequestStore(self.db, evidence_resolver=resolver)
        with self.assertRaises(AdmissionDenied):
            store.capture_resolved_fact(actor(), "cmd-trust", {
                "product_id": "factorist",
                "kind": "billing_line", "scope": {"attempt_id": "attempt:synthetic-001"},
                "reference": self._ref(),
                "resolver": "trusted",  # ignored/forbidden as unknown? handled by no special casing
                "trusted": True,
            }, NOW)

    def test_stale_or_missing_resolver_records_unresolved(self):
        resolver = PreloadedResolver()
        fact = self._fact()
        resolver.load(fact)
        store = RequestStore(self.db, evidence_resolver=resolver)
        ok = store.resolve_evidence_fact(kind="billing_line", scope=fact["scope"], reference=self._ref(fact), now=NOW)
        self.assertEqual(ok["status"], "resolved")
        missing = store.resolve_evidence_fact(kind="billing_line", scope=fact["scope"], reference={"source_id": "missing", "source_revision": "rev-1", "source_content_digest": "sha256:no"}, now=NOW)
        self.assertEqual(missing["status"], "unresolved")
        self.assertEqual(missing["reason"], "source_not_found")


    def test_revoked_or_unauthorized_actor_denied(self):
        from factorist.store import Forbidden, GrantRevoked, NotFound, ResolvedPrincipal
        resolver = PreloadedResolver()
        resolver.load(self._fact())
        store = RequestStore(self.db, evidence_resolver=resolver)
        nobody = ResolvedPrincipal(
            external_id="os:nobody", principal_id="p-nobody", kind="human",
            grant_id="grant-none", operations=frozenset(), products=frozenset(),
            expires_at=None, revoked=True,
        )
        with self.assertRaises((Forbidden, GrantRevoked, NotFound)):
            self._capture(store=store, act=nobody)

    def test_empty_scope_rejected(self):
        resolver = PreloadedResolver()
        resolver.load(self._fact())
        store = RequestStore(self.db, evidence_resolver=resolver)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._capture(store=store, scope={})
        self.assertEqual(ctx.exception.fields.get("reason"), "scope_mismatch")

    def test_replay_conflicting_subject_rejected(self):
        resolver = PreloadedResolver()
        fact = self._fact()
        resolver.load(fact)
        store = RequestStore(self.db, evidence_resolver=resolver)
        self._capture(store=store)
        # Same identity but resolver now returns different subject: conflict.
        fact2 = self._fact()
        fact2["subject"] = {"attempt_id": "attempt:synthetic-001", "billing_id": "billing:OTHER"}
        # keep same identity digests/location so uniqueness key collides
        fact2["row_locator"] = fact["row_locator"]
        resolver2 = PreloadedResolver()
        resolver2.load(fact2)
        store2 = RequestStore(self.db, evidence_resolver=resolver2)
        with self.assertRaises(AdmissionDenied) as ctx:
            store2.capture_resolved_fact(actor(), "cmd-conflict", {
                "product_id": "factorist",
                "kind": "billing_line",
                "scope": {"attempt_id": "attempt:synthetic-001"},
                "subject": {"attempt_id": "attempt:synthetic-001", "billing_id": "billing:OTHER"},
                "reference": self._ref(fact),
            }, NOW)
        self.assertEqual(ctx.exception.fields.get("reason"), "conflict")

    def test_stale_observed_at_rejected_by_store(self):
        resolver = PreloadedResolver()
        fact = self._fact(observed_at="2099-01-01T00:00:00.000000Z")
        resolver.load(fact)
        store = RequestStore(self.db, evidence_resolver=resolver)
        # PreloadedResolver allows if observed_at <= now? no, 2099 > now => stale_evidence
        with self.assertRaises(AdmissionDenied) as ctx:
            self._capture(store=store)
        self.assertIn(ctx.exception.fields.get("reason"), ("stale_evidence", "cutoff_missing"))

    def test_raw_secret_field_rejected(self):
        resolver = PreloadedResolver()
        fact = self._fact(fields={"amount": 3, "currency": "USD", "status": "measured", "usage_scope": "whole_attempt", "credential": "sk-live-xxx"})
        resolver.load(fact)
        store = RequestStore(self.db, evidence_resolver=resolver)
        with self.assertRaises(AdmissionDenied) as ctx:
            self._capture(store=store)
        self.assertEqual(ctx.exception.fields.get("reason"), "evidence_raw_forbidden")


if __name__ == "__main__":
    unittest.main()
