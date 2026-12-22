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
from .entitlement import (
    AllowancePolicyError,
    canonical_policy_digest,
    evaluate_entitlement,
    evaluate_window_entitlement,
    normalize_allowance_policy,
)
from .freshness import evaluate_freshness, to_epoch, valid_policy
from .store import (
    ROUTE_BINDING_FIELDS,
    AdmissionDenied,
    ChangedPayload,
    InvalidPayload,
    NotFound,
    StoreError,
    authorize,
    payload_digest,
    route_authority_digest,
    validate_route_authority,
)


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


def _discovery_value(state):
    """Discovery value dict, or {} for malformed containers (fail closed)."""
    if not isinstance(state, dict):
        return {}
    discovery = state.get("discovery")
    if not isinstance(discovery, dict):
        return {}
    value = discovery.get("value")
    return value if isinstance(value, dict) else {}


def _input_agent_version(allocist_input, binding):
    """Input-agent adapter_version when present as a string, else None."""
    agents = allocist_input.get("agents") if isinstance(allocist_input, dict) else None
    if not isinstance(agents, dict):
        return None
    agent = agents.get(binding.get("agent"))
    if not isinstance(agent, dict):
        return None
    version = agent.get("adapter_version")
    return version if isinstance(version, str) else None


class AdmissionService:
    def __init__(self, store, allocist_adapter, catalog, max_snapshot_age_seconds=None):
        self.store = store
        self.allocist = allocist_adapter
        self.catalog = catalog
        self.approvals = ApprovalService(store)
        self.max_snapshot_age_seconds = max_snapshot_age_seconds

    def _record_denied(self, actor, command_id, payload, now, outcome, reason,
                       snapshot_digest, decision_digest, reason_refs,
                       command_digest=None, store_reason=None):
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
                "catalog_revision": payload["allocist_input"].get("catalog_revision") or "unknown",
                "admission_reason": reason,
                "reason_refs": reason_refs,
            },
            now,
            reason=store_reason,
            command_digest=command_digest,
        )

    def admit(self, actor, command_id, payload, now, reason=None):
        """Evaluate routing and, when admissible, reserve the single slot.

        Returns a result dict for Allocist outcomes (selected /
        deferred / rejected / invalid). Raises AdmissionDenied for
        pause, slot contention, duplicates, a missing approved
        account reference, and allowance-evidence failures; grant
        problems raise the store's grant errors. Nothing in this
        step launches.
        """
        if not isinstance(payload, dict):
            raise _deny(
                self.store, actor, command_id, now,
                InvalidPayload("admit payload must be an object"),
            )
        request_id = payload.get("request_id")
        plan_id = payload.get("plan_id")
        work_id = payload.get("work_id")
        product_id = payload.get("product_id")
        # Authorization first: revoked/expired grants never reach Allocist.
        try:
            for field in ("request_id", "plan_id", "work_id", "product_id"):
                if not (isinstance(payload.get(field), str) and payload[field].strip()):
                    raise InvalidPayload(f"payload.{field} must be a non-empty string")
            if not isinstance(payload.get("allocist_input"), dict):
                raise InvalidPayload("payload.allocist_input must be an object")
            authorize(actor, "admit", product_id, now)
        except StoreError as exc:
            raise _deny(self.store, actor, command_id, now, exc) from exc
        caller_digest = payload_digest(payload, 0)
        # Ledger-first replay: identical commands (digest-verified)
        # return the original evaluation/admission without another
        # Allocist call; changed content is rejected.
        prior = self.store.find_command_outcome(actor, command_id)
        if prior is not None:
            if prior["payload_digest"] != caller_digest:
                raise _deny(
                    self.store, actor, command_id, now,
                    ChangedPayload(
                        f"command {command_id} already used with a changed payload"
                    ),
                )
            admission = self.store.admission_by_sequence(prior["outcome_sequence"])
            if admission is not None:
                if (
                    admission["request_id"] != request_id
                    or admission["plan_id"] != plan_id
                    or admission["work_id"] != work_id
                    or admission["product_id"] != product_id
                ):
                    raise _deny(
                        self.store, actor, command_id, now,
                        ChangedPayload(
                            f"command {command_id} already used with a changed payload"
                        ),
                    )
                replayed = {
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
                reservation = self.store.get_allowance_reservation_by_admission(
                    admission["admission_id"]
                )
                if reservation is not None and reservation.get("allowance_warning"):
                    replayed["allowance_warning"] = True
                return replayed
            evaluation_row = self.store.evaluation_by_sequence(prior["outcome_sequence"])
            if evaluation_row is not None:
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
            raise _deny(
                self.store, actor, command_id, now,
                ChangedPayload(
                    f"command {command_id} was already used for another operation"
                ),
            )
        # Current run authorization (P04) must hold before routing, and
        # the plan must belong to the claimed request/product.
        plan = self.approvals.get_plan(actor, plan_id, now)
        if plan["request_id"] != request_id or plan["product_id"] != product_id:
            raise _deny(
                self.store, actor, command_id, now,
                NotFound(f"plan {plan_id} not found"),
            )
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
        existing_attempt = self.store.find_attempt_by_work(plan_id, work_id)
        if existing_attempt is not None and existing_attempt.get("disposition") != "never_started":
            from .store import DuplicateRequest

            raise _deny(
                self.store, actor, command_id, now,
                DuplicateRequest(
                    "an attempt already exists for this work item",
                    reason="duplicate_request",
                ),
            )
        allocist_input = payload.get("allocist_input") or {}
        snapshot_digest = _digest(allocist_input)
        if payload.get("budget") is not None:
            budget = payload["budget"]
            if (
                not isinstance(budget, dict)
                or _digest({"budget": budget}) != plan["budget_digest"]
                or allocist_input.get("currency") not in (None, budget.get("currency"))
            ):
                raise _deny(
                    self.store, actor, command_id, now,
                    AdmissionDenied(
                        "budget does not match the approved plan budget",
                        reason="budget_mismatch",
                    ),
                )
        # P12-RM02: when the approved plan revision carries route
        # authority, the approved account and permitted bindings
        # come from that stored authority exclusively. A payload
        # required_account may only restate it; changing the
        # account consistently in payload, resource document and
        # binding still denies (unapproved_account) because the
        # stored authority is unchanged.
        stored_authority = plan.get("route_authority")
        approved_bindings = None
        if stored_authority is not None:
            try:
                validate_route_authority(stored_authority)
            except InvalidPayload:
                raise _deny(
                    self.store, actor, command_id, now,
                    AdmissionDenied(
                        "stored route authority is malformed",
                        reason="route_authority_mismatch",
                    ),
                ) from None
            if route_authority_digest(stored_authority) != plan.get("route_authority_digest"):
                raise _deny(
                    self.store, actor, command_id, now,
                    AdmissionDenied(
                        "stored route authority digest does not match its contents",
                        reason="route_authority_mismatch",
                    ),
                )
            required_account = stored_authority.get("approved_account")
            if payload.get("required_account") is not None and payload.get("required_account") != required_account:
                raise _deny(
                    self.store, actor, command_id, now,
                    AdmissionDenied(
                        "required_account does not match the approved route authority",
                        reason="unapproved_account",
                    ),
                )
            approved_bindings = stored_authority.get("permitted_bindings") or []
        # P12-RM02-F: a protected approved route binding is required
        # for admission. Missing authority holds/denies even when all
        # caller documents agree; the payload account hint may only
        # restate the trusted approved account above. (Previously a
        # payload required_account could authorize legacy plans.)
        if stored_authority is None:
            raise _deny(
                self.store, actor, command_id, now,
                AdmissionDenied(
                    "approved route authority is required for admission",
                    reason="route_authority_missing",
                ),
            )
        if not valid_policy(self.max_snapshot_age_seconds):
            # P12-N/D6: no silent unlimited-age default. The bound
            # is operator Factorist policy (constructor/CLI), never
            # caller payload text.
            raise _deny(
                self.store, actor, command_id, now,
                AdmissionDenied(
                    "snapshot age policy is not configured",
                    reason="freshness_policy_missing",
                ),
            )
        allowance_reservation = None
        allowance_warning = False
        # P12-RM01: an allowance policy persisted on the approved
        # plan revision (schema v19) is authoritative. A payload
        # policy may only restate it exactly; editing terms under
        # the same budget digest is rejected before routing, and
        # the evidence for the stored policy is still required.
        # Plans with an explicit approved exemption take no policy
        # at all. P12-RM01-F: legacy plans with neither a stored
        # policy nor an explicit exemption deny here; a caller-
        # supplied payload policy is not a substitute for plan
        # approval. Historical rows stay readable; new work needs a
        # fresh authorized revision (amend + approve).
        stored_policy = plan.get("allowance_policy")
        if stored_policy is None and not plan.get("allowance_exempt"):
            raise _deny(
                self.store, actor, command_id, now,
                AdmissionDenied(
                    "plan carries no approved allowance policy or explicit exemption",
                    reason="allowance_authorization_missing",
                ),
            )
        if plan.get("allowance_exempt") and any(
            payload.get(field) is not None
            for field in ("allowance_policy", "allowance_evidence", "allowance_operation")
        ):
            raise _deny(
                self.store, actor, command_id, now,
                AdmissionDenied(
                    "plan carries an approved allowance exemption",
                    reason="allowance_exempt_conflict",
                ),
            )
        if stored_policy is not None:
            approved_currency = None
            if isinstance(payload.get("budget"), dict):
                approved_currency = payload["budget"].get("currency")
            if stored_policy is not None:
                # Re-normalize the stored canonical policy and
                # verify its digest before trusting it: a store
                # row whose digest does not self-certify denies
                # cleanly instead of raising KeyError downstream.
                try:
                    policy = normalize_allowance_policy(
                        stored_policy,
                        approved_budget_digest=plan["budget_digest"],
                        approved_currency=stored_policy.get("currency"),
                    )
                except AllowancePolicyError as exc:
                    raise _deny(
                        self.store, actor, command_id, now,
                        AdmissionDenied(
                            "stored allowance policy is invalid: " + ", ".join(exc.reasons),
                            reason="policy_revision_mismatch",
                        ),
                    ) from exc
                if canonical_policy_digest(policy) != plan.get("allowance_policy_digest"):
                    raise _deny(
                        self.store, actor, command_id, now,
                        AdmissionDenied(
                            "stored allowance policy digest does not match its contents",
                            reason="policy_revision_mismatch",
                        ),
                    )
                if payload.get("allowance_policy") is not None:
                    try:
                        claimed = normalize_allowance_policy(
                            payload["allowance_policy"],
                            approved_budget_digest=plan["budget_digest"],
                            approved_currency=approved_currency,
                        )
                    except AllowancePolicyError as exc:
                        raise _deny(
                            self.store, actor, command_id, now,
                            AdmissionDenied(
                                "allowance policy is not bound to the approved plan revision: "
                                + ", ".join(exc.reasons),
                                reason=exc.reasons[0],
                            ),
                        ) from exc
                    if canonical_policy_digest(claimed) != plan.get("allowance_policy_digest"):
                        raise _deny(
                            self.store, actor, command_id, now,
                            AdmissionDenied(
                                "allowance policy does not match the approved plan policy",
                                reason="policy_revision_mismatch",
                            ),
                        )
            evidence = payload.get("allowance_evidence")
            if not isinstance(evidence, dict):
                raise _deny(
                    self.store, actor, command_id, now,
                    AdmissionDenied(
                        "allowance evidence is required with an allowance policy",
                        reason="allowance_evidence_missing",
                    ),
                )
            # P12-O: a proven maximum bound is required to reserve.
            # Capacity is pre-checked here and rechecked inside the
            # admission transaction (atomic with the slot claim).
            operation = payload.get("allowance_operation")
            if not isinstance(operation, dict):
                raise _deny(
                    self.store, actor, command_id, now,
                    AdmissionDenied(
                        "allowance operation is required with an allowance policy",
                        reason="unknown_maximum_cost",
                    ),
                )
            operation_id = operation.get("operation_id")
            max_bound = operation.get("max_bound")
            if not (isinstance(operation_id, str) and operation_id.strip()) or not (
                isinstance(max_bound, int)
                and not isinstance(max_bound, bool)
                and 0 <= max_bound <= 2**63 - 1
            ):
                raise _deny(
                    self.store, actor, command_id, now,
                    AdmissionDenied(
                        "allowance operation requires an id and a proven maximum bound",
                        reason="unknown_maximum_cost",
                    ),
                )
            # P12-P/RM06 fan-out: every allowance operation must
            # declare a proven request bound. When the policy caps
            # internal calls, the bound must also fit the cap;
            # without a policy cap the declared bound itself is
            # the independently enforceable maximum. Unknown or
            # unbounded fan-out refuses the route before routing.
            request_bound = operation.get("request_bound")
            if not (
                isinstance(request_bound, int)
                and not isinstance(request_bound, bool)
                and 1 <= request_bound <= 2**63 - 1
            ):
                raise _deny(
                    self.store, actor, command_id, now,
                    AdmissionDenied(
                        "operation fan-out bound is required",
                        reason="fanout_unbounded",
                    ),
                )
            if (
                policy.get("max_requests_per_operation") is not None
                and request_bound > policy["max_requests_per_operation"]
            ):
                raise _deny(
                    self.store, actor, command_id, now,
                    AdmissionDenied(
                        "operation fan-out bound exceeds policy cap",
                        reason="request_bound_exceeded",
                    ),
                )
            if self.store.get_allowance_reservation(policy["allowance_key"], operation_id) is not None:
                raise _deny(
                    self.store, actor, command_id, now,
                    AdmissionDenied(
                        "allowance operation already reserved",
                        reason="duplicate_operation",
                    ),
                )
            decided_epoch = to_epoch(now)
            # P12-RM04: reserve against every applicable window
            # (fixed calendar + rolling periods active now).
            # No applicable window at decision time denies
            # before routing (expired/not-yet-active window).
            from .entitlement import applicable_windows

            windows = applicable_windows(policy, decided_epoch) if decided_epoch is not None else []
            if not windows:
                raise _deny(
                    self.store, actor, command_id, now,
                    AdmissionDenied(
                        "no allowance window is active at decision time",
                        reason="outside_window",
                    ),
                )
            # P12-AC04: independent trusted coverage, identity, units,
            # usage and cutoff per active window. Multi-window policies
            # require per-window attribution (or an explicit shared
            # aggregate proving coverage for each affected window).
            window_observations = {}
            applicable_keys = [w["key"] for w in windows]
            for window in windows:
                result = evaluate_window_entitlement(policy, evidence, now, window, applicable_keys)
                if result["outcome"] not in ("measurable_complete", "verified_zero"):
                    raise _deny(
                        self.store, actor, command_id, now,
                        AdmissionDenied(
                            "allowance evidence does not establish measurable capacity: "
                            + ", ".join(result["reasons"]),
                            reason=result["reasons"][0],
                        ),
                    )
                obs = result.get("observation") or evidence
                if int(obs.get("value") or 0) > max_bound:
                    raise _deny(
                        self.store, actor, command_id, now,
                        AdmissionDenied(
                            "evidence value exceeds the proven maximum bound",
                            reason="unknown_maximum_cost",
                        ),
                    )
                external_consumption = int(obs.get("value") or 0)
                if policy["sharing"] == "shared":
                    external_consumption += int(obs.get("other_consumption") or 0)
                external_observed_at = (
                    to_epoch(obs.get("observed_at"))
                    if policy["sharing"] == "shared"
                    else None
                )
                window_observations[window["key"]] = {
                    "window_key": window["key"],
                    "identity": obs.get("identity"),
                    "coverage": obs.get("coverage"),
                    "unit": obs.get("unit"),
                    "value": int(obs.get("value") or 0),
                    "other_consumption": int(obs.get("other_consumption") or 0) if policy["sharing"] == "shared" else None,
                    "observed_at": obs.get("observed_at"),
                    "expires_at": obs.get("expires_at"),
                    "external_consumption": external_consumption,
                    "external_observed_at": external_observed_at,
                }
                balances = self.store.allowance_balances(
                    policy["allowance_key"], window["key"],
                    confirmed_after_epoch=external_observed_at,
                )
                if balances.get("retained_unknown"):
                    raise _deny(
                        self.store, actor, command_id, now,
                        AdmissionDenied(
                            "an allowance reservation has unknown effects",
                            reason="unknown_effects_outstanding",
                        ),
                    )
                if balances["units"] and set(balances["units"]) != {policy["unit"]}:
                    raise _deny(
                        self.store, actor, command_id, now,
                        AdmissionDenied(
                            "allowance unit incompatible with existing reservations",
                            reason="incompatible_unit",
                        ),
                    )
                if policy["denominator"] is not None and (
                    external_consumption
                    + balances["confirmed"]
                    + balances["outstanding"]
                    + max_bound
                    > policy["denominator"]
                ):
                    raise _deny(
                        self.store, actor, command_id, now,
                        AdmissionDenied(
                            "allowance capacity exhausted in window",
                            reason="insufficient_capacity",
                        ),
                    )
                projected = (
                    external_consumption
                    + balances["confirmed"]
                    + balances["outstanding"]
                    + max_bound
                )
                if policy.get("hard_limit") is not None and projected > policy["hard_limit"]:
                    raise _deny(
                        self.store, actor, command_id, now,
                        AdmissionDenied(
                            "allowance hard limit exceeded",
                            reason="hard_limit_exceeded",
                        ),
                    )
                if window["key"] in self.store.latched_windows(policy["allowance_key"]):
                    raise _deny(
                        self.store, actor, command_id, now,
                        AdmissionDenied(
                            "allowance pause is latched for this window",
                            reason="threshold_pause_latched",
                        ),
                    )
                if (
                    policy.get("pause_on_threshold")
                    and policy.get("warning_threshold") is not None
                    and projected >= policy["warning_threshold"]
                ):
                    self.store.latch_allowance_window(
                        policy["allowance_key"], window["key"], actor, now,
                        product_id=product_id,
                        policy_revision_digest=plan.get("allowance_policy_digest"),
                        scope_id=policy.get("scope_id"),
                        period_key=window["key"],
                    )
                    raise _deny(
                        self.store, actor, command_id, now,
                        AdmissionDenied(
                            "allowance pause threshold reached",
                            reason="threshold_pause",
                        ),
                    )
                if (
                    policy.get("warning_threshold") is not None
                    and projected >= policy["warning_threshold"]
                ):
                    allowance_warning = True
            # Backward-compatible top-level fields use first window.
            first_obs = window_observations[windows[0]["key"]]
            allowance_reservation = {
                "operation_id": operation_id,
                "allowance_key": policy["allowance_key"],
                "budget_digest": plan["budget_digest"],
                "allowance_policy_digest": plan.get("allowance_policy_digest"),
                "policy_revision_digest": plan.get("allowance_policy_digest"),
                "scope_id": policy.get("scope_id"),
                "unit": policy["unit"],
                "denominator": policy["denominator"],
                "windows": windows,
                "max_bound": max_bound,
                "request_bound": request_bound,
                "warning_threshold": policy.get("warning_threshold"),
                "hard_limit": policy.get("hard_limit"),
                "pause_on_threshold": bool(policy.get("pause_on_threshold")),
                "allowance_warning": allowance_warning,
                "external_consumption": first_obs["external_consumption"],
                "external_observed_at": first_obs["external_observed_at"],
                "window_observations": window_observations,
            }
        exit_code, decision, raw = self.allocist.route(allocist_input)
        if exit_code == 2 or decision is None:
            return {
                **self._record_denied(
                    actor, command_id, payload, now, "invalid", "invalid_input",
                    snapshot_digest,
                    hashlib.sha256(raw.encode("utf-8")).hexdigest() if raw else None,
                    [{"exit_code": exit_code}],
                    command_digest=caller_digest, store_reason=reason,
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
        outcome_doc = decision.get("outcome") if isinstance(decision, dict) else None
        decision_digest = _digest(decision)
        if not isinstance(outcome_doc, dict) or not isinstance(outcome_doc.get("kind"), str):
            return {
                **self._record_denied(
                    actor, command_id, payload, now, "invalid", "malformed_decision",
                    snapshot_digest, decision_digest, [],
                    command_digest=caller_digest, store_reason=reason,
                ),
                "reason": "malformed_decision",
            }
        outcome = outcome_doc.get("kind")
        if outcome != "Selected":
            normalized = outcome.lower()
            if normalized not in ("deferred", "rejected"):
                normalized = "invalid"
            refs = outcome_doc.get("blocked") or outcome_doc.get("reasons") or []
            return {
                **self._record_denied(
                    actor, command_id, payload, now, normalized, None,
                    snapshot_digest, decision_digest, refs,
                    command_digest=caller_digest, store_reason=reason,
                ),
                "reason": None,
            }
        # Selected: revalidate binding, freshness, enforcement, account,
        # and resource identity before reserving. No fallback.
        binding = outcome_doc.get("binding")
        if not isinstance(binding, dict) or not all(
            isinstance(binding.get(field), str) and binding[field].strip()
            for field in ("resource", "agent", "model", "selector", "provider", "account", "profile")
        ):
            return {
                **self._record_denied(
                    actor, command_id, payload, now, "invalid", "malformed_decision",
                    snapshot_digest, decision_digest, [],
                    command_digest=caller_digest, store_reason=reason,
                ),
                "reason": "malformed_decision",
            }
        catalog_revision = allocist_input.get("catalog_revision")
        catalog_entries = self.catalog.get(catalog_revision) if isinstance(self.catalog, dict) else None
        entry = catalog_entries.get(binding.get("agent")) if isinstance(catalog_entries, dict) else None
        deny_reason = None
        if (
            not isinstance(entry, dict)
            or not all(
                isinstance(entry.get(key), str) and entry[key].strip()
                for key in ("launcher_agent", "adapter_executable", "adapter_version", "selector")
            )
        ):
            deny_reason = "unsupported_binding"
        elif binding.get("selector") != entry["selector"]:
            deny_reason = "selector_mismatch"
        elif stored_authority is not None and binding.get("account") != required_account:
            deny_reason = "unapproved_account"
        else:
            resources = allocist_input.get("resources") or {}
            resource_doc = resources.get(binding.get("resource"))
            state = (allocist_input.get("state") or {}).get("resources", {}).get(
                binding.get("resource")
            )
            evaluated_at = allocist_input.get("evaluated_at")
            input_version = _input_agent_version(allocist_input, binding)
            if resource_doc is None or state is None:
                deny_reason = "resource_identity_mismatch"
            elif resource_doc.get("agent") != binding.get("agent"):
                deny_reason = "resource_identity_mismatch"
            elif binding.get("account") != resource_doc.get("account"):
                deny_reason = "account_mismatch"
            elif binding.get("provider") != resource_doc.get("provider"):
                deny_reason = "provider_mismatch"
            elif binding.get("model") != resource_doc.get("model"):
                deny_reason = "model_mismatch"
            elif binding.get("selector") != resource_doc.get("selector"):
                deny_reason = "resource_selector_mismatch"
            elif (
                binding.get("profile") != resource_doc.get("profile")
                or _discovery_value(state).get("profile") != binding.get("profile")
            ):
                deny_reason = "profile_mismatch"
            elif (
                not isinstance(_discovery_value(state).get("adapter_version"), str)
                or _discovery_value(state).get("adapter_version")
                != entry["adapter_version"]
                or (
                    input_version is not None
                    and input_version != entry["adapter_version"]
                )
            ):
                deny_reason = "adapter_version_mismatch"
            elif stored_authority is not None and not any(
                bool(constraint)
                and all(
                    field in ROUTE_BINDING_FIELDS
                    and (entry.get(field) if field == "adapter_version" else binding.get(field))
                    == constraint[field]
                    for field in constraint
                )
                for constraint in approved_bindings or []
                if isinstance(constraint, dict)
            ):
                # adapter_version is a catalog property, not a
                # binding field: it is compared against the
                # catalog entry, all other fields against the
                # selected binding.
                deny_reason = "binding_not_permitted"
            else:
                # P12-N/D6-D7: freshness judged at evaluation and
                # admission times, per evidence kind, with the
                # configured age bound (required, validated above).
                freshness_outcome, freshness_reasons = evaluate_freshness(
                    max_age_seconds=self.max_snapshot_age_seconds,
                    evaluation_time=evaluated_at,
                    admission_time=now,
                    availability=state.get("availability") if isinstance(state, dict) else None,
                    discovery=state.get("discovery") if isinstance(state, dict) else None,
                    operator_list=payload.get("available_resources"),
                    resource=binding.get("resource"),
                )
                if freshness_outcome == "deny":
                    deny_reason = freshness_reasons[0]
                if deny_reason is None:
                    exact = (resource_doc.get("capabilities") or {}).get("exact_selection")
                    discovery = (state.get("discovery") or {}).get("value") or {}
                    if exact is not True or discovery.get("selection_supported") is not True:
                        deny_reason = "selection_unenforceable"
                if deny_reason is None:
                    advertised = (
                        ((state.get("discovery") or {}).get("value") or {}).get(
                            "advertised"
                        )
                        or []
                    )
                    if binding.get("selector") not in advertised:
                        deny_reason = "selector_not_advertised"
        if deny_reason is not None:
            return {
                **self._record_denied(
                    actor, command_id, payload, now, "selected", deny_reason,
                    snapshot_digest, decision_digest, [],
                    command_digest=caller_digest, store_reason=reason,
                ),
                "reason": deny_reason,
            }
        result = self.store.admit_reserved(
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
                "max_snapshot_age_seconds": self.max_snapshot_age_seconds,
                "allowance_reservation": allowance_reservation,
            },
            now,
            reason=reason,
            command_digest=caller_digest,
        ) | {"admitted": True, "outcome": "selected"}
        if allowance_warning:
            result["allowance_warning"] = True
        return result

    def set_pause(self, actor, command_id, product_id, paused, now, reason=None, expected_head_sequence=None):
        return self.store.set_pause(
            actor, command_id, {"product_id": product_id, "paused": paused}, now,
            reason=reason, expected_head_sequence=expected_head_sequence,
        )
