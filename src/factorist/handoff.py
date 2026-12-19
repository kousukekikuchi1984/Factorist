"""Immutable scoped handoff snapshots (P12-S).

Builds a content-addressed snapshot of one authorized work item
from pinned store/Contextist evidence using an explicit field
allowlist. Generation alone grants no reader access: snapshots are
internal product-scoped records, and disclosure is governed by
the separate owner-approval and read-grant steps (P12-T/U).
Chat history, prompts, raw logs, credentials, unrelated work,
and unapproved content are excluded by construction — the
builder only reads the allowlisted summaries below.
"""

import hashlib
import json

from .store import AdmissionDenied, NotFound, StoreError, authorize


def _canonical_digest(content):
    encoded = json.dumps(
        content, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _check_summary(checks_json):
    try:
        checks = json.loads(checks_json or "[]")
    except (TypeError, ValueError) as exc:
        raise ValueError("malformed checks_json") from exc
    if not isinstance(checks, list):
        raise ValueError("malformed checks_json")
    summary = []
    for check in checks:
        if not isinstance(check, dict) or not isinstance(check.get("id"), str):
            raise ValueError("malformed check entry")
        if not isinstance(check.get("status"), str):
            raise ValueError("malformed check status")
        summary.append({"id": check["id"], "status": check["status"]})
    return summary


def _json_list(raw, field):
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"malformed {field}") from exc
    if not isinstance(value, list):
        raise ValueError(f"malformed {field}")
    return value


def _rev_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


class HandoffService:
    def __init__(self, store):
        self.store = store

    def build_snapshot(self, actor, payload, now, contextist_bundle=None):
        """Build (and persist) the snapshot for one work item.

        payload: {request_id, work_id}. `contextist_bundle` is an
        optional retrieve_context-shaped bundle; when supplied it
        must be ready and its Contextist revision must match the
        stored link head, else the build fails closed.
        """
        if not isinstance(payload, dict):
            raise self.store._deny(
                actor, "handoff:build", now,
                AdmissionDenied("snapshot payload must be an object", reason="snapshot_malformed"),
            )
        request_id = payload.get("request_id")
        work_id = payload.get("work_id")
        if not (isinstance(request_id, str) and request_id.strip()) or not (
            isinstance(work_id, str) and work_id.strip()
        ):
            raise self.store._deny(
                actor, "handoff:build", now,
                AdmissionDenied("request_id and work_id are required", reason="snapshot_malformed"),
            )
        try:
            authorize(actor, "read_request", None, now)
        except StoreError as exc:
            raise self.store._deny(actor, f"handoff:{request_id}", now, exc) from exc
        # Product scope is checked before any source fetch.
        request_row = self.store.fetch_request_row(request_id)
        if request_row is None or request_row["product_id"] not in actor.products:
            raise self.store._deny(
                actor, f"handoff:{request_id}", now,
                NotFound(f"work {work_id} not found for request {request_id}"),
            )
        source = self.store.fetch_handoff_source(request_id, work_id)
        if source is None:
            raise self.store._deny(
                actor, f"handoff:{request_id}", now,
                NotFound(f"work {work_id} not found for request {request_id}"),
            )
        plan = source["plan"]
        if plan["product_id"] != request_row["product_id"]:
            raise self.store._deny(
                actor, f"handoff:{request_id}", now,
                AdmissionDenied(
                    "plan product does not match the request product",
                    reason="snapshot_unresolved",
                ),
            )
        link = source["context_link"]
        if link is None:
            raise self.store._deny(
                actor, f"handoff:{request_id}", now,
                AdmissionDenied(
                    "no Contextist link/checkpoint for this request",
                    reason="snapshot_unresolved",
                ),
            )
        constraints = []
        questions = []
        objectives = []
        bundle_identity = None
        if contextist_bundle is not None:
            def _unresolved(message):
                return self.store._deny(
                    actor, f"handoff:{request_id}", now,
                    AdmissionDenied(message, reason="snapshot_unresolved"),
                )

            if not isinstance(contextist_bundle, dict) or contextist_bundle.get("status") != "ready":
                raise _unresolved("context bundle is not ready")
            bundle_contextist = contextist_bundle.get("contextist")
            if not isinstance(bundle_contextist, dict):
                raise _unresolved("context bundle is malformed")
            # The bundle is bound to this request/product/work and
            # to the stored link: a bundle read for another
            # product/request/work can never enter the snapshot.
            if (
                contextist_bundle.get("request_id") != request_id
                or contextist_bundle.get("product_id") != plan["product_id"]
                or bundle_contextist.get("work_id") != link["contextist_work_id"]
            ):
                raise _unresolved("context bundle is bound to another request/product/work")
            bundle_revision = _rev_int(bundle_contextist.get("revision"))
            link_revision = _rev_int(link["head_revision"])
            bundle_generation = _rev_int(bundle_contextist.get("generation"))
            link_generation = _rev_int(link["head_generation"])
            # P12-RM10: exact trusted revision AND generation only.
            # Stale bundles, newer bundles, and bundles missing a
            # generation all fail closed — identical text from a
            # different revision can never enter the snapshot.
            if (
                bundle_revision is None
                or link_revision is None
                or bundle_revision != link_revision
                or bundle_generation is None
                or link_generation is None
                or bundle_generation != link_generation
            ):
                raise _unresolved(
                    "context bundle revision/generation does not exactly match the stored link"
                )
            mandatory = bundle_contextist.get("mandatory") or {}
            if not isinstance(mandatory, dict):
                raise _unresolved("context bundle mandatory sections are malformed")

            def _texts(key):
                rows = mandatory.get(key) or []
                if not isinstance(rows, list) or not all(
                    isinstance(r, str) and r.strip() and len(r) <= 2000 for r in rows
                ):
                    raise _unresolved(f"context bundle {key} entries are malformed")
                return list(rows)

            objectives = _texts("objectives")
            constraints = _texts("constraints")
            questions = _texts("questions")
            # P12-RM10: record the actual full bundle identity in the
            # canonical content so the digest binds it.
            bundle_identity = {
                "contextist_work_id": link["contextist_work_id"],
                "revision": bundle_revision,
                "generation": bundle_generation,
            }

        attempts_by_id = {a["attempt_id"]: a for a in source["attempts"]}
        for verification in source["verifications"]:
            if verification["attempt_id"] not in attempts_by_id:
                raise self.store._deny(
                    actor, f"handoff:{request_id}", now,
                    AdmissionDenied(
                        "verification references an unknown attempt",
                        reason="snapshot_unresolved",
                    ),
                )
        for observation in source["observations"]:
            if len(observation.get("evidence_source") or "") > 256:
                raise self.store._deny(
                    actor, f"handoff:{request_id}", now,
                    AdmissionDenied(
                        "observation evidence_source label is oversized",
                        reason="snapshot_unresolved",
                    ),
                )
        for source_row in source["sources"]:
            if not source_row.get("digest") or not source_row.get("source_id"):
                raise self.store._deny(
                    actor, f"handoff:{request_id}", now,
                    AdmissionDenied(
                        "registered source reference is unresolved",
                        reason="snapshot_unresolved",
                    ),
                )

        try:
            _json_list(source["work"]["depends_on_json"], "depends_on_json")
            for _attempt in source["attempts"]:
                _json_list(_attempt["hold_reasons_json"], "hold_reasons_json")
                _json_list(_attempt["patch_paths_json"], "patch_paths_json")
            _summaries = [_check_summary(v["checks_json"]) for v in source["verifications"]]
        except ValueError as exc:
            raise self.store._deny(
                actor, f"handoff:{request_id}", now,
                AdmissionDenied(
                    f"stored evidence is malformed: {exc}",
                    reason="snapshot_unresolved",
                ),
            ) from exc
        latest_attempt = source["attempts"][-1] if source["attempts"] else None
        content = {
            "schema_version": 1,
            "work": {
                "work_id": work_id,
                "plan_id": plan["plan_id"],
                "plan_revision": plan["revision"],
                "request_id": request_id,
                "product_id": plan["product_id"],
                "title": source["work"]["title"],
                "depends_on": _json_list(source["work"]["depends_on_json"], "depends_on_json"),
            },
            "requirements": {
                "requirements_digest": plan["requirements_digest"],
                "criteria_digest": plan["criteria_digest"],
                "target_digest": plan["target_digest"],
                "budget_digest": plan["budget_digest"],
                "plan_digest": plan["plan_digest"],
            },
            "objectives": objectives,
            "constraints": constraints,
            "open_questions": questions,
            "approved_decisions": [
                {
                    "grant_id": g["grant_id"],
                    "kind": g["kind"],
                    "subject_digest": g["subject_digest"],
                    "work_id": g["work_id"],
                    "approved_by": g["approved_by"],
                    "approver_kind": g["approver_kind"],
                    "created_at": g["created_at"],
                }
                for g in source["grants"]
            ],
            "execution": [
                {
                    "attempt_id": a["attempt_id"],
                    "state": a["state"],
                    "selector": a["selector"],
                    "receipt_status": a["receipt_status"],
                    "identity_evidence": a["identity_evidence"],
                    "hold_reasons": _json_list(a["hold_reasons_json"], "hold_reasons_json"),
                    "tree_digest_after": a["tree_digest_after"],
                    "patch_digest": a["patch_digest"],
                    "patch_paths": _json_list(a["patch_paths_json"], "patch_paths_json"),
                    "report_digest": a["report_digest"],
                    "created_at": a["created_at"],
                    "finished_at": a["finished_at"],
                }
                for a in source["attempts"]
            ],
            "verification": [
                {
                    "verification_id": v["verification_id"],
                    "attempt_id": v["attempt_id"],
                    "result": v["result"],
                    "tree_digest": v["tree_digest"],
                    "oracle_version": v["oracle_version"],
                    "checks": summary,
                    "verified_by": v["verified_by"],
                    "created_at": v["created_at"],
                }
                for v, summary in zip(source["verifications"], _summaries)
            ],
            "acceptance": [
                {
                    "acceptance_id": a["acceptance_id"],
                    "attempt_id": a["attempt_id"],
                    "verification_id": a["verification_id"],
                    "tree_digest": a["tree_digest"],
                    "accepted_by": a["accepted_by"],
                    "created_at": a["created_at"],
                }
                for a in source["acceptances"]
            ],
            "observations": [
                {
                    "observation_id": o["observation_id"],
                    "attempt_id": o["attempt_id"],
                    "role": o["role"],
                    "evidence_source": o["evidence_source"],
                    "started_at": o["started_at"],
                    "ended_at": o["ended_at"],
                }
                for o in source["observations"]
            ],
            "sources": [
                {
                    "source_id": s["source_id"],
                    "revision": s["revision"],
                    "digest": s["digest"],
                    "scope_type": s["scope_type"],
                    "scope_id": s["scope_id"],
                    "authority_class": s["authority_class"],
                }
                for s in source["sources"]
            ],
            "checkpoint": {
                "contextist_work_id": link["contextist_work_id"],
                "head_revision": link["head_revision"],
                "head_generation": link["head_generation"],
            },
            **({"contextist_bundle": bundle_identity} if bundle_identity is not None else {}),
            "artifact_status": (
                {
                    "state": latest_attempt["state"],
                    "tree_digest_after": latest_attempt["tree_digest_after"],
                    "patch_digest": latest_attempt["patch_digest"],
                }
                if latest_attempt is not None
                else {"state": "none"}
            ),
        }
        digest = _canonical_digest(content)
        return self.store.create_handoff_snapshot(actor, content, digest, now)

    def preview_snapshot(self, actor, snapshot_id, now):
        """Owner-only preview of a snapshot before deciding.

        Authority is the `approve_handoff` operation on the
        protected principal; previewing grants nothing.
        """
        snapshot = self.store.get_handoff_snapshot(actor, snapshot_id, now)
        try:
            authorize(actor, "approve_handoff", snapshot["product_id"], now)
        except StoreError as exc:
            raise self.store._deny(actor, f"handoff-preview:{snapshot_id}", now, exc) from exc
        decisions = self.store._conn.execute(
            "SELECT COUNT(*) FROM handoff_approvals WHERE snapshot_id = ?",
            (snapshot_id,),
        ).fetchone()[0]
        content = snapshot["content"]
        return {
            "snapshot_id": snapshot_id,
            "digest": snapshot["digest"],
            "work": content["work"],
            "requirements": content["requirements"],
            "objectives": content["objectives"],
            "constraints": content["constraints"],
            "open_questions": content["open_questions"],
            "approved_decisions": content["approved_decisions"],
            "execution": content["execution"],
            "verification": content["verification"],
            "acceptance": content["acceptance"],
            "observations": content["observations"],
            "sources": content["sources"],
            "artifact_status": content["artifact_status"],
            "checkpoint": content["checkpoint"],
            "contextist_bundle": content.get("contextist_bundle"),
            "expected_version": int(decisions),
            "latest_decision": self.store.latest_handoff_decision(actor, snapshot_id, now),
        }

    def issue_grant(self, actor, command_id, payload, now, reason=None, known_recipients=None):
        """Issue a scoped read grant under a current approval (P12-U)."""
        return self.store.issue_handoff_grant(
            actor, command_id, payload, now, reason, known_recipients=known_recipients
        )

    def revoke_grant(self, actor, command_id, payload, now, reason):
        return self.store.revoke_handoff_grant(actor, command_id, payload, now, reason)

    def read_granted(self, actor, snapshot_id, now, offset=0, limit=None):
        """Recipient-only snapshot read; reauthorized on every call."""
        return self.store.read_handoff_snapshot_granted(
            actor, snapshot_id, now, offset=offset, limit=limit
        )

    def decide_snapshot(self, actor, command_id, payload, now, reason):
        """Record an owner approve/reject decision (P12-T).

        Payload: {snapshot_id, digest, recipient_principal_id,
        expected_version, decision}. The store revalidates
        authority, participants, and the expected version inside
        its transaction. A decision alone grants no access.
        """
        return self.store.decide_handoff_snapshot(
            actor, command_id, payload, now, reason
        )
