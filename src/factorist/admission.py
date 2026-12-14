"""Routing and single-slot admission (P05).

The actual Allocist CLI recommends; Factorist decides. An Allocist
``Selected`` outcome never launches anything by itself: admission
revalidates run authorization, pause state, evidence freshness,
exact-selection enforcement, billing account, and resource
availability, then atomically claims the single slot and records
dispatch intent. Deferred/Rejected/invalid outcomes are persisted
as evaluations with reason references and admit nothing. Launch
itself stays disabled in this step.
"""

import hashlib
import json
import os
import subprocess

from .approvals import ApprovalService
from .store import AdmissionDenied, StoreError, authorize


class AllocistAdapter:
    """Thin client for the pinned Allocist CLI (stdin/stdout JSON)."""

    def __init__(self, binary):
        self.binary = str(binary)

    def route(self, input_document):
        """Return (exit_code, decision_or_none, raw_stdout)."""
        try:
            result = subprocess.run(
                [self.binary],
                input=json.dumps(input_document),
                capture_output=True,
                text=True,
                env={"PATH": os.environ.get("PATH", "")},
                timeout=30,
            )
        except FileNotFoundError as exc:
            raise AdmissionDenied(
                "Allocist binary not found", reason="adapter_binary_missing"
            ) from exc
        except PermissionError as exc:
            raise AdmissionDenied(
                "Allocist binary is not executable", reason="adapter_binary_unexecutable"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise AdmissionDenied(
                "Allocist call timed out", reason="adapter_timeout"
            ) from exc
        decision = None
        try:
            parsed = json.loads(result.stdout)
            if isinstance(parsed, dict):
                decision = parsed
        except (json.JSONDecodeError, ValueError):
            decision = None
        return result.returncode, decision, result.stdout


def _digest(document):
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _deny(store, actor, command_id, now, exc):
    return store._deny(actor, command_id, now, exc)


class AdmissionService:
    def __init__(self, store, allocist_adapter, catalog):
        self.store = store
        self.allocist = allocist_adapter
        self.catalog = catalog
        self.approvals = ApprovalService(store)

    def _record_denied(self, actor, command_id, payload, now, outcome, reason,
                       snapshot_digest, decision_digest, reason_refs):
        return self.store.record_evaluation(
            actor,
            command_id,
            {
                "request_id": payload["request_id"],
                "plan_id": payload["plan_id"],
                "work_id": payload["work_id"],
                "product_id": payload["product_id"],
                "outcome": outcome,
                "snapshot_digest": snapshot_digest,
                "decision_digest": decision_digest,
                "catalog_revision": payload["allocist_input"].get("catalog_revision", ""),
                "admission_reason": reason,
                "reason_refs": reason_refs,
            },
            now,
        )

    def admit(self, actor, command_id, payload, now, reason=None):
        """Evaluate routing and, when admissible, reserve the single slot.

        Returns a result dict for Allocist outcomes (selected /
        deferred / rejected / invalid). Raises AdmissionDenied for
        pause, slot contention, and duplicates; grant problems raise
        the store's grant errors. Nothing in this step launches.
        """
        request_id = payload.get("request_id")
        plan_id = payload.get("plan_id")
        work_id = payload.get("work_id")
        product_id = payload.get("product_id")
        # Authorization first: revoked/expired grants never reach Allocist.
        try:
            authorize(actor, "admit", product_id, now)
        except StoreError as exc:
            raise _deny(self.store, actor, command_id, now, exc) from exc
        # Ledger-first replay: identical commands return the original
        # evaluation/admission without another Allocist call.
        prior = self.store.find_command_outcome(actor, command_id)
        if prior is not None:
            if prior["outcome_version"] == 1:
                admission = self.store.get_admission(
                    actor, f"adm-{prior['outcome_sequence']}", now
                )
                return {
                    "admitted": True,
                    "outcome": "selected",
                    "admission_id": admission["admission_id"],
                    "evaluation_id": admission["evaluation_id"],
                    "intent_id": f"intent-{prior['outcome_sequence']}",
                    "work_id": work_id,
                    "plan_id": plan_id,
                    "sequence": prior["outcome_sequence"],
                    "replayed": True,
                }
            evaluation = self.store.get_evaluation(
                actor, f"eval-{prior['outcome_sequence']}", now
            )
            return {
                "admitted": False,
                "outcome": evaluation["outcome"],
                "reason": evaluation.get("admission_reason"),
                "evaluation_id": evaluation["evaluation_id"],
                "sequence": prior["outcome_sequence"],
                "replayed": True,
            }
        # Current run authorization (P04) must hold before routing.
        self.approvals.get_plan(actor, plan_id, now)
        authorization = self.approvals.run_authorization(work_id, plan_id=plan_id)
        if not authorization["authorized"]:
            raise _deny(
                self.store, actor, command_id, now,
                AdmissionDenied(
                    f"run not authorized: {authorization['reason']}",
                    reason=authorization["reason"],
                ),
            )
        if self.store.is_paused(product_id):
            raise _deny(
                self.store, actor, command_id, now,
                AdmissionDenied("admission paused for this product", reason="paused"),
            )
        allocist_input = payload.get("allocist_input") or {}
        snapshot_digest = _digest(allocist_input)
        exit_code, decision, raw = self.allocist.route(allocist_input)
        if exit_code == 2 or decision is None:
            return {
                **self._record_denied(
                    actor, command_id, payload, now, "invalid", "invalid_input",
                    snapshot_digest, _digest(raw) if raw else None, [],
                ),
                "reason": "invalid_input",
            }
        if exit_code != 0:
            raise _deny(
                self.store, actor, command_id, now,
                AdmissionDenied(
                    f"Allocist exited {exit_code}", reason="adapter_error"
                ),
            )
        outcome = (decision.get("outcome") or {}).get("kind")
        decision_digest = _digest(decision)
        if outcome != "Selected":
            normalized = outcome.lower() if isinstance(outcome, str) else "invalid"
            if normalized not in ("deferred", "rejected"):
                normalized = "invalid"
            refs = (decision.get("outcome") or {}).get("blocked") or (
                (decision.get("outcome") or {}).get("reasons") or []
            )
            return {
                **self._record_denied(
                    actor, command_id, payload, now, normalized, None,
                    snapshot_digest, decision_digest, refs,
                ),
                "reason": None,
            }
        # Selected: revalidate binding, freshness, enforcement, account,
        # and resource identity before reserving. No fallback.
        binding = (decision.get("outcome") or {}).get("binding") or {}
        catalog_revision = allocist_input.get("catalog_revision")
        entry = self.catalog.get(catalog_revision, {}).get(binding.get("agent"))
        deny_reason = None
        if entry is None:
            deny_reason = "unsupported_binding"
        elif binding.get("selector") != entry["selector"]:
            deny_reason = "selector_mismatch"
        else:
            resources = allocist_input.get("resources") or {}
            resource_doc = resources.get(binding.get("resource"))
            state = (allocist_input.get("state") or {}).get("resources", {}).get(
                binding.get("resource")
            )
            evaluated_at = allocist_input.get("evaluated_at")
            if resource_doc is None or state is None:
                deny_reason = "resource_identity_mismatch"
            elif resource_doc.get("agent") != binding.get("agent"):
                deny_reason = "resource_identity_mismatch"
            else:
                for evidence_kind in ("availability", "discovery"):
                    expires_at = (state.get(evidence_kind) or {}).get("expires_at")
                    if (
                        isinstance(expires_at, (int, float))
                        and isinstance(evaluated_at, (int, float))
                        and expires_at <= evaluated_at
                    ):
                        deny_reason = "stale_facts"
                        break
                if deny_reason is None:
                    exact = (resource_doc.get("capabilities") or {}).get("exact_selection")
                    discovery = (state.get("discovery") or {}).get("value") or {}
                    if exact is not True or discovery.get("selection_supported") is not True:
                        deny_reason = "selection_unenforceable"
                if deny_reason is None and payload.get("required_account") is not None:
                    if binding.get("account") != payload["required_account"]:
                        deny_reason = "account_mismatch"
                if deny_reason is None:
                    advertised = (
                        ((state.get("discovery") or {}).get("value") or {}).get(
                            "advertised"
                        )
                        or []
                    )
                    if binding.get("selector") not in advertised:
                        deny_reason = "selector_not_advertised"
                if deny_reason is None:
                    available = payload.get("available_resources")
                    if available is not None and binding.get("resource") not in available:
                        deny_reason = "resource_unavailable"
        if deny_reason is not None:
            return {
                **self._record_denied(
                    actor, command_id, payload, now, "selected", deny_reason,
                    snapshot_digest, decision_digest, [],
                ),
                "reason": deny_reason,
            }
        return self.store.admit_reserved(
            actor,
            command_id,
            {
                "request_id": request_id,
                "plan_id": plan_id,
                "work_id": work_id,
                "product_id": product_id,
                "snapshot_digest": snapshot_digest,
                "decision_digest": decision_digest,
                "catalog_revision": catalog_revision,
                "reason_refs": [],
                "resource": binding["resource"],
                "agent": binding["agent"],
                "selector": binding["selector"],
                "model": binding["model"],
                "provider": binding["provider"],
                "account": binding["account"],
                "profile": binding["profile"],
                "launcher_agent": entry["launcher_agent"],
                "adapter_executable": entry["adapter_executable"],
                "adapter_version": entry["adapter_version"],
            },
            now,
            reason=reason,
        ) | {"admitted": True, "outcome": "selected"}

    def set_pause(self, actor, command_id, product_id, paused, now, reason=None):
        return self.store.set_pause(
            actor, command_id, {"product_id": product_id, "paused": paused}, now, reason=reason
        )
