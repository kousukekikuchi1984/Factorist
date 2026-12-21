"""Allowance evidence evaluation bound to an approved plan revision (P12-L).

Implements the product decision described in
docs/entitlement-evidence.md: a normalized allowance policy is
tied to the approved plan budget revision digest. Since
P12-RM01 the canonical policy itself is persisted on the
approved plan revision (schema v19) and is authoritative at
admission: payload restatements must match it exactly, and
evidence for the stored terms is required before routing.
Legacy plans without a stored policy or explicit exemption
are historical only (P12-RM01-F); admission/dispatch deny them. This module is a pure decision helper —
it performs no I/O, knows no provider semantics, and never
infers consumption from tokens, names, or charge labels.
Allocist remains the recommender and is not consulted here.
"""

import hashlib
import json
import math
from datetime import datetime, timezone

PRECEDENCE = [
    "evidence_policy_mismatch",
    "unsupported_source",
    "evidence_malformed",
    "unbounded_fallback",
    "stale_evidence",
    "observation_time_invalid",
    "outside_window",
    "incompatible_unit",
    "missing_denominator",
    "partial_coverage",
    "unknown_consumption",
    "estimated_consumption",
    "ambiguous_sharing",
    "unsupported_enforcement",
]

ENFORCEMENT_LEVELS = {"provider_enforced", "host_reserved", "observation_only", "none"}
ADMISSIBLE_ENFORCEMENT = {"provider_enforced", "host_reserved"}


class AllowancePolicyError(ValueError):
    """Policy is not bound to the approved revision or is malformed."""

    def __init__(self, reasons):
        super().__init__(", ".join(reasons))
        self.reasons = list(reasons)


def _present(value):
    return isinstance(value, str) and value.strip() != ""


def _valid_amount(value):
    # Bounded to the SQLite INTEGER range so persisted policy
    # amounts can never overflow at insert time.
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value <= 2**63 - 1
    )


def _to_epoch(value):
    """Epoch seconds from an int/float or ISO-8601 string, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return float(value) if value >= 0 else None
    if isinstance(value, float):
        return value if math.isfinite(value) and value >= 0 else None
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _normalize_window_entry(entry):
    """Normalize one fixed/rolling window entry, or None if invalid."""
    if not isinstance(entry, dict):
        return None
    if entry.get("kind") == "fixed":
        start = _to_epoch(entry.get("start"))
        end = _to_epoch(entry.get("end"))
        if start is None or end is None or not start < end:
            return None
        return {"kind": "fixed", "start": start, "end": end}
    if entry.get("kind") == "rolling":
        # Normalized rolling entries carry "anchor"; caller
        # payloads use "anchor_at". Both round-trip identically.
        anchor = _to_epoch(entry.get("anchor_at", entry.get("anchor")))
        duration = entry.get("duration_seconds")
        if anchor is None or not _valid_amount(duration) or duration == 0:
            return None
        return {"kind": "rolling", "anchor": anchor, "duration_seconds": duration}
    return None


def applicable_windows(policy, decided_epoch):
    """Window descriptors active at `decided_epoch` (RM04).

    Returns one descriptor per applicable policy window (fixed
    calendar windows contain the instant; rolling windows are
    keyed by the anchored period containing it). Denominator is
    shared across windows by the caller.
    """
    if policy.get("mode") == "fixed_request_count":
        return [{"kind": "fixed_request_count", "key": "fixed"}]
    windows = policy.get("windows")
    if not windows:
        single = policy.get("window")
        windows = [single] if single else []
    descriptors = []
    for w in windows:
        if w.get("kind") == "fixed":
            if w["start"] <= decided_epoch < w["end"]:
                descriptors.append({
                    "kind": "fixed",
                    "key": f"{int(w['start'])}:{int(w['end'])}",
                    "start": int(w["start"]), "end": int(w["end"]),
                })
        elif w.get("kind") == "rolling":
            if decided_epoch >= w["anchor"]:
                offset = int((decided_epoch - w["anchor"]) // w["duration_seconds"])
                wstart = int(w["anchor"]) + offset * w["duration_seconds"]
                descriptors.append({
                    "kind": "rolling",
                    "key": f"{wstart}:{wstart + w['duration_seconds']}",
                    "start": wstart, "end": wstart + w["duration_seconds"],
                })
    return descriptors


def normalize_allowance_policy(raw, *, approved_budget_digest, approved_currency=None):
    """Validate and normalize a host-supplied allowance policy.

    The policy is bound to the approved plan budget revision:
    `budget_revision_digest` must equal the plan's digest. A
    `windowed` policy measures consumption per fixed/rolling
    window; a `fixed_request_count` policy caps total requests
    for the plan and carries no window. Monetary currency, when
    present, must match the approved plan currency and is kept
    strictly separate from entitlement units.
    """
    reasons = []
    if not isinstance(raw, dict):
        raise AllowancePolicyError(["policy_malformed"])
    if raw.get("budget_revision_digest") != approved_budget_digest:
        reasons.append("policy_revision_mismatch")
    mode = raw.get("mode", "windowed")
    if mode not in ("windowed", "fixed_request_count"):
        reasons.append("policy_malformed")
        mode = "windowed"
    for field in ("allowance_key", "scope_id", "unit"):
        if not _present(raw.get(field)):
            reasons.append("policy_field_missing")
    if raw.get("sharing") not in ("shared", "independent"):
        reasons.append("policy_field_missing")
    if raw.get("enforcement") not in ENFORCEMENT_LEVELS:
        reasons.append("policy_malformed")
    # Evidence source and fallback posture are part of the
    # canonical policy (P12-RM01): only provider-entitlement
    # evidence can establish consumption, and an unbounded
    # fallback is never an approved term.
    evidence_source = raw.get("evidence_source", "provider_entitlement")
    if evidence_source != "provider_entitlement":
        reasons.append("unsupported_source")
    fallback_unbounded = raw.get("fallback_unbounded", False)
    if not isinstance(fallback_unbounded, bool):
        reasons.append("policy_malformed")
        fallback_unbounded = False
    elif fallback_unbounded:
        reasons.append("unbounded_fallback")
    currency = raw.get("currency")
    if currency is not None and not _present(currency):
        reasons.append("policy_malformed")
    if (
        currency is not None
        and approved_currency is not None
        and currency != approved_currency
    ):
        reasons.append("currency_mismatch")

    denominator = raw.get("denominator")
    if denominator is not None and not _valid_amount(denominator):
        reasons.append("policy_malformed")

    # P12-P threshold policy (all optional, exact ints when present):
    # warning_threshold -> warn at/above; hard_limit -> deny above;
    # pause_on_threshold -> reaching the warning threshold denies
    # instead of warning; max_requests_per_operation caps the
    # declared per-operation internal fan-out bound.
    warning = raw.get("warning_threshold")
    hard = raw.get("hard_limit")
    for value in (warning, hard, raw.get("max_requests_per_operation")):
        if value is not None and not _valid_amount(value):
            reasons.append("policy_malformed")
    if _valid_amount(warning) and _valid_amount(hard) and warning > hard:
        reasons.append("policy_malformed")
    pause_on_threshold = raw.get("pause_on_threshold", False)
    if not isinstance(pause_on_threshold, bool):
        reasons.append("policy_malformed")
        pause_on_threshold = False
    if pause_on_threshold and not _valid_amount(warning):
        # A pause policy without a threshold could never pause:
        # reject it instead of silently accepting a no-op policy.
        reasons.append("policy_malformed")

    window = raw.get("window")
    normalized_windows = None
    normalized_window = None
    if mode == "fixed_request_count":
        if window is not None:
            reasons.append("policy_malformed")
        if denominator is None:
            reasons.append("policy_field_missing")
    elif isinstance(window, list):
        # P12-RM04: multiple applicable windows (e.g. a fixed
        # calendar window plus a rolling window) may constrain
        # one operation; every entry must be well formed.
        if not window:
            reasons.append("policy_malformed")
        normalized_windows = []
        for entry in window:
            normalized_entry = _normalize_window_entry(entry)
            if normalized_entry is None:
                reasons.append("policy_malformed")
            else:
                normalized_windows.append(normalized_entry)
        if normalized_windows:
            normalized_window = normalized_windows[0]
    elif isinstance(window, dict):
        # A normalized policy round-trips through its "windows"
        # list when present (the stored canonical form); a bare
        # dict is the single-window form.
        listed = raw.get("windows")
        if isinstance(listed, list) and listed:
            normalized_windows = []
            for entry in listed:
                normalized_entry = _normalize_window_entry(entry)
                if normalized_entry is None:
                    reasons.append("policy_malformed")
                else:
                    normalized_windows.append(normalized_entry)
            normalized_window = normalized_windows[0] if normalized_windows else None
        else:
            normalized_window = _normalize_window_entry(window)
            if normalized_window is None:
                reasons.append("policy_malformed")
            else:
                normalized_windows = [normalized_window]
    else:
        reasons.append("policy_malformed")

    if reasons:
        # Deterministic order, duplicates removed.
        ordered = [r for r in dict.fromkeys(reasons)]
        raise AllowancePolicyError(ordered)
    return {
        "mode": mode,
        "allowance_key": raw["allowance_key"],
        "sharing": raw["sharing"],
        "scope_id": raw["scope_id"],
        "unit": raw["unit"],
        "denominator": denominator,
        "currency": currency,
        "enforcement": raw["enforcement"],
        "budget_revision_digest": raw.get("budget_revision_digest"),
        "window": normalized_window,
        # Multi-window policies carry the full list; single-window
        # canonical forms omit it so pre-RM04 stored digests stay
        # verifiable (v19 compatibility).
        **({"windows": normalized_windows} if normalized_windows and len(normalized_windows) > 1 else {}),
        "warning_threshold": warning,
        "hard_limit": hard,
        "pause_on_threshold": pause_on_threshold,
        "max_requests_per_operation": raw.get("max_requests_per_operation"),
        "evidence_source": evidence_source,
        "fallback_unbounded": fallback_unbounded,
    }


def canonical_policy_digest(normalized_policy):
    """SHA-256 of the canonical JSON form of a normalized policy."""
    canonical = json.dumps(
        normalized_policy, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _entry_contains(entry, epoch, observed):
    if entry is None:
        return epoch is not None
    if entry["kind"] == "fixed":
        if not (entry["start"] <= epoch < entry["end"]):
            return False
        return observed is None or entry["start"] <= observed < entry["end"]
    if epoch < entry["anchor"]:
        return False
    if observed is None:
        return True
    duration = entry["duration_seconds"]
    active_start = entry["anchor"] + int((epoch - entry["anchor"]) // duration) * duration
    return active_start <= observed < active_start + duration


def _window_contains(policy, epoch, observed=None):
    """True when decision (and observation) fall in every active window."""
    if policy["mode"] == "fixed_request_count":
        return True
    entries = policy.get("windows") or (
        [policy["window"]] if policy.get("window") else []
    )
    return all(_entry_contains(entry, epoch, observed) for entry in entries)


def _window_observation(evidence, window_key, applicable_keys):
    """Select the observation for window_key.

    Supports:
    - legacy single observation (only safe for one applicable window)
    - evidence['per_window'] dict keyed by window key
    - evidence['per_window'] list of {window_key:..., ...}
    - shared aggregate with explicit coverage_proof binding exact
      period set/pool/scope/unit/usage/validity/cutoff (TB05);
      covers_all_windows or caller-supplied covers_windows lists
      alone are rejected
    """
    if not isinstance(evidence, dict):
        return None, ["evidence_malformed"]
    per_window = evidence.get("per_window")
    if per_window is None:
        covers = evidence.get("covers_windows")
        has_aggregate_claim = isinstance(covers, list) or evidence.get("covers_all_windows") is True
        proof = evidence.get("coverage_proof")
        if has_aggregate_claim or isinstance(proof, dict):
            if not isinstance(proof, dict):
                # TB05: covers_all_windows flag or caller-supplied key
                # list alone is not proof of the exact period set/pool/
                # unit/scope/usage/validity/cutoff.
                return None, ["partial_coverage"]
            # Exact period set: proof must enumerate every applicable
            # window key and no others.
            proof_keys = proof.get("window_keys")
            if not isinstance(proof_keys, list) or not all(isinstance(k, str) and k for k in proof_keys):
                return None, ["partial_coverage"]
            if len(proof_keys) != len(set(proof_keys)):
                return None, ["partial_coverage"]
            if set(proof_keys) != set(applicable_keys) or window_key not in proof_keys:
                return None, ["partial_coverage"]
            # Contradictory aggregate claims are not proof.
            if isinstance(covers, list):
                if not all(isinstance(k, str) for k in covers) or set(covers) != set(applicable_keys):
                    return None, ["partial_coverage"]
            if evidence.get("covers_all_windows") is True:
                # Flag may be present only alongside a valid explicit proof;
                # the proof is authoritative, but the flag alone is never enough.
                pass
            required = {
                "window_keys", "allowance_key", "scope_id", "unit",
                "value", "other_consumption", "observed_at", "expires_at",
            }
            missing = [k for k in required if k not in proof]
            if missing:
                return None, ["partial_coverage"]
            # Bind proof semantics to the observation values.
            for field in ("unit", "value", "other_consumption", "observed_at", "expires_at"):
                if proof.get(field) != evidence.get(field):
                    return None, ["ambiguous_sharing"]
            return evidence, []
        if len(applicable_keys) == 1 and applicable_keys[0] == window_key:
            return evidence, []
        return None, ["ambiguous_sharing"]
    required = ("value", "observed_at", "expires_at", "coverage", "unit", "identity")
    if isinstance(per_window, dict):
        obs = per_window.get(window_key)
        if not isinstance(obs, dict):
            return None, ["unknown_consumption"]
        missing = [k for k in required if k not in obs]
        if missing:
            return None, ["ambiguous_sharing"]
        # Inherit only non-attribution metadata.
        base = {k: v for k, v in evidence.items() if k not in ("per_window", "covers_windows", "covers_all_windows", "value", "other_consumption", "observed_at", "expires_at", "coverage", "unit", "identity")}
        return {**base, **obs, "window_key": window_key}, []
    if isinstance(per_window, list):
        matches = [item for item in per_window if isinstance(item, dict) and item.get("window_key") == window_key]
        if len(matches) > 1:
            return None, ["ambiguous_sharing"]
        if len(matches) == 0:
            return None, ["unknown_consumption"]
        obs = matches[0]
        missing = [k for k in required if k not in obs]
        if missing:
            return None, ["ambiguous_sharing"]
        base = {k: v for k, v in evidence.items() if k not in ("per_window", "covers_windows", "covers_all_windows", "value", "other_consumption", "observed_at", "expires_at", "coverage", "unit", "identity")}
        return {**base, **obs, "window_key": window_key}, []
    return None, ["evidence_malformed"]


def evaluate_window_entitlement(policy, evidence, decided_at, window, applicable_keys):
    """Evaluate entitlement for one active window."""
    reasons = []
    obs, obs_reasons = _window_observation(evidence, window["key"], applicable_keys)
    if obs is None:
        return {"outcome": "invalid", "reasons": obs_reasons, "remaining_capacity": None, "mode": policy.get("mode"), "window_key": window["key"]}
    per_window_mode = isinstance(evidence, dict) and (
        evidence.get("per_window") is not None
        or isinstance(evidence.get("covers_windows"), list)
        or evidence.get("covers_all_windows") is True
    )
    identity = obs.get("identity")
    if per_window_mode or len(applicable_keys) != 1:
        if not isinstance(identity, str) or not identity.strip():
            reasons.append("ambiguous_sharing")
    if obs.get("observed_at") is None:
        reasons.append("stale_evidence")
    if (per_window_mode or len(applicable_keys) != 1) and "coverage" not in obs:
        reasons.append("partial_coverage")
    if (per_window_mode or len(applicable_keys) != 1) and "unit" not in obs:
        reasons.append("incompatible_unit")
    if policy.get("sharing") == "shared" and "other_consumption" not in obs:
        reasons.append("ambiguous_sharing")

    # TB05: common aggregate requires explicit proof binding the
    # exact period set, pool, unit, scope, usage, validity and cutoff.
    if isinstance(evidence, dict) and evidence.get("per_window") is None and isinstance(evidence.get("coverage_proof"), dict):
        proof = evidence["coverage_proof"]
        if proof.get("allowance_key") != policy.get("allowance_key"):
            reasons.append("ambiguous_sharing")
        if proof.get("scope_id") != policy.get("scope_id"):
            reasons.append("ambiguous_sharing")
        if proof.get("unit") != policy.get("unit") or obs.get("unit") != policy.get("unit"):
            reasons.append("incompatible_unit")
        # usage + validity + cutoff must be present (consistency with
        # the observation values is enforced in _window_observation;
        # cutoff/window containment is enforced by evaluate_entitlement).
        for field in ("value", "observed_at", "expires_at"):
            if proof.get(field) is None:
                reasons.append("partial_coverage")
        if policy.get("sharing") == "shared" and proof.get("other_consumption") is None:
            reasons.append("ambiguous_sharing")

    # Evaluate against this specific window so per-window cutoffs can differ.
    eval_policy = dict(policy)
    if policy.get("mode") == "windowed" and len(applicable_keys) > 1:
        # Narrow to the selected window for the window-containment check.
        # Use a synthetic single-window policy carrying the same terms.
        if window.get("kind") == "fixed":
            eval_policy = {**policy, "window": {"kind": "fixed", "start": window["start"], "end": window["end"]}}
            eval_policy.pop("windows", None)
        elif window.get("kind") == "rolling":
            # Represent the active period as a fixed window for containment.
            eval_policy = {**policy, "window": {"kind": "fixed", "start": window["start"], "end": window["end"]}}
            eval_policy.pop("windows", None)
        elif window.get("kind") == "fixed_request_count":
            eval_policy = {**policy, "mode": "fixed_request_count"}
            eval_policy.pop("windows", None)
            eval_policy.pop("window", None)
    result = evaluate_entitlement(eval_policy, obs, decided_at)
    merged = list(dict.fromkeys(reasons + result["reasons"]))
    if result["outcome"] in ("measurable_complete", "verified_zero") and reasons:
        primary = next((r for r in PRECEDENCE if r in merged), "ambiguous_sharing")
        return {"outcome": "invalid", "reasons": merged, "remaining_capacity": None, "mode": policy.get("mode"), "window_key": window["key"], "observation": obs, "primary": primary}
    return {**result, "reasons": merged or result["reasons"], "window_key": window["key"], "observation": obs}


def evaluate_entitlement(policy, evidence, decided_at):
    """Classify one evidence observation against a normalized policy.

    Returns {outcome, reasons, remaining_capacity, mode}. Charge
    fields in the evidence are ignored for entitlement purposes:
    they are a separate evidence kind and can never establish
    consumption, remaining capacity, or a measured zero.
    """
    reasons = []
    decided = _to_epoch(decided_at)
    if decided is None:
        raise ValueError("decided_at must be a valid timestamp")
    if not isinstance(evidence, dict):
        evidence = {}

    claimed = evidence.get("allowance")
    if isinstance(claimed, dict):
        mismatched = (
            claimed.get("allowance_key", policy["allowance_key"]) != policy["allowance_key"]
            or claimed.get("scope_id", policy["scope_id"]) != policy["scope_id"]
            or claimed.get("unit", policy["unit"]) != policy["unit"]
            or claimed.get("denominator") != policy["denominator"]
            or claimed.get("sharing", policy["sharing"]) != policy["sharing"]
        )
        if mismatched:
            reasons.append("evidence_policy_mismatch")

    if evidence.get("status") == "unsupported" or evidence.get("source_kind") != policy.get(
        "evidence_source", "provider_entitlement"
    ):
        # Allowlist, not blacklist: only provider entitlement
        # evidence can establish consumption. Token counts, worker
        # usage, price labels, and billing lines cannot.
        reasons.append("unsupported_source")
    status = evidence.get("status")
    value = evidence.get("value")
    if status not in ("measured", "estimated", "unavailable", "unsupported"):
        reasons.append("evidence_malformed")
    elif status in ("measured", "estimated") and not _valid_amount(value):
        reasons.append("evidence_malformed")
    elif status in ("unavailable", "unsupported") and value is not None:
        reasons.append("evidence_malformed")
    if evidence.get("fallback_unbounded") is True:
        reasons.append("unbounded_fallback")

    expires = _to_epoch(evidence.get("expires_at"))
    if expires is None or expires <= decided:
        reasons.append("stale_evidence")
    observed = _to_epoch(evidence.get("observed_at"))
    if observed is None or observed > decided:
        reasons.append("observation_time_invalid")
    elif not _window_contains(policy, decided, observed):
        reasons.append("outside_window")
    elif not _window_contains(policy, decided):
        reasons.append("outside_window")
    if evidence.get("unit") != policy["unit"]:
        reasons.append("incompatible_unit")
    if policy.get("denominator") is None:
        reasons.append("missing_denominator")
    if evidence.get("coverage") != "whole_attempt":
        reasons.append("partial_coverage")
    if evidence.get("status") == "unavailable" or (
        evidence.get("value") is None and evidence.get("status") != "unsupported"
    ):
        reasons.append("unknown_consumption")
    if evidence.get("status") == "estimated":
        reasons.append("estimated_consumption")

    other = evidence.get("other_consumption")
    if policy["sharing"] == "shared" and not _valid_amount(other):
        reasons.append("ambiguous_sharing")

    reasons = [r for r in PRECEDENCE if r in reasons]
    if reasons:
        return {
            "outcome": reasons[0],
            "reasons": reasons,
            "remaining_capacity": None,
            "mode": policy["mode"],
        }
    if policy["enforcement"] not in ADMISSIBLE_ENFORCEMENT:
        return {
            "outcome": "unsupported_enforcement",
            "reasons": ["unsupported_enforcement"],
            "remaining_capacity": None,
            "mode": policy["mode"],
        }
    value = evidence["value"]
    remaining = policy["denominator"] - value
    if policy["sharing"] == "shared":
        remaining -= other
    return {
        "outcome": "verified_zero" if value == 0 else "measurable_complete",
        "reasons": [],
        "remaining_capacity": remaining,
        "mode": policy["mode"],
    }
