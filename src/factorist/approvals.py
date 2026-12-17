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

from .entitlement import AllowancePolicyError, canonical_policy_digest, normalize_allowance_policy
from .store import InvalidPayload, plan_digest_material, route_authority_digest


def _digest(document):
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _is_hex(value, lengths):
    return (
        isinstance(value, str)
        and len(value) in lengths
        and all(c in "0123456789abcdef" for c in value)
    )


def validate_semantic(semantic):
    """Fail closed on missing/typoed semantic inputs instead of digesting empties."""
    if not isinstance(semantic, dict):
        raise InvalidPayload("plan semantic payload must be an object")
    for field in ("requirements", "criteria"):
        value = semantic.get(field)
        if (
            not isinstance(value, list)
            or not value
            or not all(isinstance(v, str) and v.strip() for v in value)
        ):
            raise InvalidPayload(f"semantic.{field} must be a non-empty list of strings")
    target = semantic.get("target")
    if not isinstance(target, dict):
        raise InvalidPayload("semantic.target must be an object")
    if not (isinstance(target.get("repo"), str) and target["repo"].strip()):
        raise InvalidPayload("semantic.target.repo is required")
    if not _is_hex(target.get("base_commit"), (40, 64)):
        raise InvalidPayload("semantic.target.base_commit must be a full 40/64-hex commit")
    if "allowed_paths" in target:
        allowed = target["allowed_paths"]
        if not isinstance(allowed, list) or not all(
            isinstance(p, str) and p.strip() for p in allowed
        ):
            raise InvalidPayload("semantic.target.allowed_paths must be a list of strings")
    budget = semantic.get("budget")
    if not isinstance(budget, dict):
        raise InvalidPayload("semantic.budget must be an object")
    for field in ("cap", "currency"):
        if not (isinstance(budget.get(field), str) and budget[field].strip()):
            raise InvalidPayload(f"semantic.budget.{field} is required")
    # P12-RM01: allowance policy is bound by plan approval, or the
    # plan explicitly records an authorized exemption. Both, or a
    # non-bool exemption flag, is ambiguous and fails closed.
    has_policy = semantic.get("allowance_policy") is not None
    exempt = semantic.get("allowance_exempt", False)
    if not isinstance(exempt, bool):
        raise InvalidPayload("semantic.allowance_exempt must be a boolean")
    if has_policy and exempt:
        raise InvalidPayload(
            "semantic.allowance_policy and semantic.allowance_exempt are mutually exclusive"
        )
    if has_policy and not isinstance(semantic.get("allowance_policy"), dict):
        raise InvalidPayload("semantic.allowance_policy must be an object")
    # P12-RM02: route authority (approved account + permitted
    # bindings) is optional-but-validated here and bound into the
    # plan digest when present; legacy plans without it keep the
    # pre-existing admission behavior.
    if semantic.get("route_authority") is not None:
        authority = semantic["route_authority"]
        if not isinstance(authority, dict):
            raise InvalidPayload("semantic.route_authority must be an object")
        account = authority.get("approved_account")
        if not (isinstance(account, str) and account.strip()):
            raise InvalidPayload("route_authority.approved_account is required")
        bindings = authority.get("permitted_bindings")
        if not isinstance(bindings, list) or not bindings:
            raise InvalidPayload("route_authority.permitted_bindings must be a non-empty list")
        for binding in bindings:
            if not isinstance(binding, dict):
                raise InvalidPayload("route_authority.permitted_bindings entries must be objects")
            for field in (
                "resource", "agent", "provider", "model",
                "selector", "profile", "adapter_version",
            ):
                if field in binding and not (
                    isinstance(binding[field], str) and binding[field].strip()
                ):
                    raise InvalidPayload(
                        f"route_authority binding {field} must be a non-empty string"
                    )
            if not any(
                field in binding
                for field in ("resource", "agent", "provider", "model", "selector", "profile", "adapter_version")
            ):
                raise InvalidPayload("route_authority binding requires at least one constraint")
    refs = semantic.get("specification_refs") or []
    if not isinstance(refs, list):
        raise InvalidPayload("semantic.specification_refs must be a list")
    for ref in refs:
        if not isinstance(ref, dict):
            raise InvalidPayload("specification_refs entries must be objects")
        if not (isinstance(ref.get("source_id"), str) and ref["source_id"].strip()):
            raise InvalidPayload("specification_refs.source_id is required")
        revision = ref.get("revision")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            raise InvalidPayload("specification_refs.revision must be a positive integer")
        if not _is_hex(ref.get("digest"), (64,)):
            raise InvalidPayload("specification_refs.digest must be 64 lowercase hex chars")
    return semantic


def compute_plan_digests(semantic):
    validate_semantic(semantic)
    requirements_digest = _digest(
        {
            "requirements": semantic.get("requirements") or [],
            "specification_refs": semantic.get("specification_refs") or [],
        }
    )
    criteria_digest = _digest({"criteria": semantic.get("criteria") or []})
    target_digest = _digest({"target": semantic.get("target") or {}})
    budget_digest = _digest({"budget": semantic.get("budget") or {}})
    # P12-RM01: normalize the allowance policy against this exact
    # budget revision and persist its canonical form + digest on
    # the plan revision, so plan approval binds the policy terms
    # (windows, sharing, thresholds, units, evidence source,
    # enforcement, fallback, monetary currency bound).
    allowance_policy = None
    allowance_policy_digest = None
    if semantic.get("allowance_policy") is not None:
        try:
            allowance_policy = normalize_allowance_policy(
                semantic["allowance_policy"],
                approved_budget_digest=budget_digest,
                approved_currency=(semantic.get("budget") or {}).get("currency"),
            )
        except AllowancePolicyError as exc:
            raise InvalidPayload(
                "semantic.allowance_policy is invalid: " + ", ".join(exc.reasons)
            ) from exc
        allowance_policy_digest = canonical_policy_digest(allowance_policy)
    allowance_exempt = bool(semantic.get("allowance_exempt", False))
    route_authority = semantic.get("route_authority")
    authority_digest = (
        route_authority_digest(route_authority) if route_authority is not None else None
    )
    plan_digest = plan_digest_material(
        {
            "requirements_digest": requirements_digest,
            "criteria_digest": criteria_digest,
            "target_digest": target_digest,
            "budget_digest": budget_digest,
            "mode": semantic.get("mode"),
        },
        allowance_policy_digest,
        allowance_exempt,
        route_authority_digest_value=authority_digest,
    )
    return {
        "requirements_digest": requirements_digest,
        "criteria_digest": criteria_digest,
        "target_digest": target_digest,
        "budget_digest": budget_digest,
        "plan_digest": plan_digest,
        "allowance_policy": allowance_policy,
        "allowance_policy_digest": allowance_policy_digest,
        "allowance_exempt": allowance_exempt,
        "route_authority": route_authority,
        "route_authority_digest": authority_digest,
    }


class ApprovalService:
    def __init__(self, store):
        self.store = store

    def _check_spec_drift(self, semantic):
        # Registered sources must be referenced at their current
        # revision/digest (fail-closed); unregistered refs are opaque.
        product_id = semantic.get("product_id")
        for ref in semantic.get("specification_refs") or []:
            history = self.store.list_source_history(ref["source_id"], product_id)
            if not history:
                continue
            latest = max(history, key=lambda row: row["revision"])
            if latest["revision"] != ref["revision"] or latest["digest"] != ref["digest"]:
                raise InvalidPayload(
                    f"specification reference drift for {ref['source_id']}: "
                    f"registered revision {latest['revision']} digest "
                    f"{latest['digest'][:12]} != referenced {ref['revision']} "
                    f"{ref['digest'][:12]}"
                )

    def _plan_payload(self, semantic, digests):
        policy = digests.pop("allowance_policy")
        authority = digests.pop("route_authority")
        payload = {**digests, "work_items": semantic.get("work_items") or []}
        # Route authority keys omitted when undeclared (legacy /
        # inherit-on-amend), mirroring the allowance handling.
        if authority is not None:
            payload["route_authority_json"] = json.dumps(
                authority, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            payload["route_authority_digest"] = digests["route_authority_digest"]
        else:
            payload.pop("route_authority_digest", None)
        # Omit the allowance keys entirely when the semantic
        # declares neither a policy nor an exemption: the store
        # distinguishes omitted (legacy/inherit-on-amend) from an
        # explicit empty declaration.
        if policy is not None:
            payload["allowance_policy_json"] = json.dumps(
                policy, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            payload["allowance_exempt"] = 0
        elif digests["allowance_exempt"]:
            payload["allowance_policy_json"] = None
            payload["allowance_policy_digest"] = None
            payload["allowance_exempt"] = 1
        else:
            payload.pop("allowance_policy_digest", None)
            payload.pop("allowance_exempt", None)
        return payload

    def create_plan(self, actor, command_id, semantic, now, reason=None):
        validate_semantic(semantic)
        self._check_spec_drift(semantic)
        payload = {
            "request_id": semantic["request_id"],
            "product_id": semantic["product_id"],
            "mode": semantic.get("mode"),
            **self._plan_payload(semantic, compute_plan_digests(semantic)),
        }
        return self.store.create_plan(actor, command_id, payload, now, reason=reason)

    def amend_plan(self, actor, command_id, semantic, now, reason=None):
        validate_semantic(semantic)
        self._check_spec_drift(semantic)
        payload = {
            "plan_id": semantic["plan_id"],
            "mode": semantic.get("mode"),
            **self._plan_payload(semantic, compute_plan_digests(semantic)),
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

    def record_work_pass(self, actor, command_id, plan_id, work_id, now, reason=None):
        return self.store.record_work_pass(
            actor, command_id, {"plan_id": plan_id, "work_id": work_id}, now, reason=reason
        )

    def get_plan(self, actor, plan_id, now):
        return self.store.get_plan(actor, plan_id, now)

    def run_authorization(self, work_id, plan_id=None):
        return self.store.run_authorization(work_id, plan_id=plan_id)

    def check_run_authorization(self, actor, plan_id, work_id, now):
        """Actor-scoped authorization check (plan read + product scope)."""
        self.store.get_plan(actor, plan_id, now)
        return self.store.run_authorization(work_id, plan_id=plan_id)
