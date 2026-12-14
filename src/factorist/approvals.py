"""Versioned approvals and dependent work (P04).

Semantic plan inputs are digested here — requirement (bound with its
specification references), criteria, target, and budget — and the
plan digest binds those components plus the mode. The store persists
immutable plan revisions and separate grants (requirement, plan,
run, rejection); editing any input creates a new revision via amend,
which supersedes the old grants for execution while keeping them
readable. Advisory plans may be proposed but never approved or
executed; bounded delegation is refused in this slice.
"""

import hashlib
import json


def _digest(document):
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_plan_digests(semantic):
    requirements_digest = _digest(
        {
            "requirements": semantic.get("requirements") or [],
            "specification_refs": semantic.get("specification_refs") or [],
        }
    )
    criteria_digest = _digest({"criteria": semantic.get("criteria") or []})
    target_digest = _digest({"target": semantic.get("target") or {}})
    budget_digest = _digest({"budget": semantic.get("budget") or {}})
    plan_digest = _digest(
        {
            "requirements_digest": requirements_digest,
            "criteria_digest": criteria_digest,
            "target_digest": target_digest,
            "budget_digest": budget_digest,
            "mode": semantic.get("mode"),
        }
    )
    return {
        "requirements_digest": requirements_digest,
        "criteria_digest": criteria_digest,
        "target_digest": target_digest,
        "budget_digest": budget_digest,
        "plan_digest": plan_digest,
    }


class ApprovalService:
    def __init__(self, store):
        self.store = store

    def create_plan(self, actor, command_id, semantic, now, reason=None):
        payload = {
            "request_id": semantic["request_id"],
            "product_id": semantic["product_id"],
            "mode": semantic.get("mode"),
            **compute_plan_digests(semantic),
            "work_items": semantic.get("work_items") or [],
        }
        return self.store.create_plan(actor, command_id, payload, now, reason=reason)

    def amend_plan(self, actor, command_id, semantic, now, reason=None):
        payload = {
            "plan_id": semantic["plan_id"],
            **compute_plan_digests(semantic),
            "work_items": semantic.get("work_items") or [],
        }
        return self.store.amend_plan(actor, command_id, payload, now, reason=reason)

    def approve_requirement(self, actor, command_id, plan_id, now, reason=None):
        return self.store.approve_requirement(
            actor, command_id, {"plan_id": plan_id}, now, reason=reason
        )

    def approve_plan(self, actor, command_id, plan_id, now, reason=None):
        return self.store.approve_plan(
            actor, command_id, {"plan_id": plan_id}, now, reason=reason
        )

    def reject_plan(self, actor, command_id, plan_id, now, reason=None):
        return self.store.reject_plan(
            actor, command_id, {"plan_id": plan_id}, now, reason=reason
        )

    def approve_run(self, actor, command_id, plan_id, work_id, now, reason=None):
        return self.store.approve_run(
            actor, command_id, {"plan_id": plan_id, "work_id": work_id}, now, reason=reason
        )

    def record_work_pass(self, actor, command_id, work_id, now, reason=None):
        return self.store.record_work_pass(
            actor, command_id, {"work_id": work_id}, now, reason=reason
        )

    def get_plan(self, actor, plan_id, now):
        return self.store.get_plan(actor, plan_id, now)

    def run_authorization(self, work_id):
        return self.store.run_authorization(work_id)
