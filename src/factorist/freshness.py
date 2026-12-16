"""Admission freshness and availability boundaries (P12-N, D6-D7).

Pure decision helper implementing docs/evidence-freshness.md:
evaluation time (Allocist ``evaluated_at``, epoch seconds) is
distinguished from admission time (Factorist ``now``), the
max-age policy must be configured by the operator (no silent
unlimited default), and availability/discovery evidence is
checked independently at evaluation and admission. Used by
AdmissionService at reservation time and by ExecutionService
immediately before launch when freshness evidence is supplied.
"""

import math
from datetime import datetime, timezone

PRECEDENCE = [
    "admission_time_invalid",
    "freshness_policy_missing",
    "evaluation_time_invalid",
    "future_evaluation",
    "stale_snapshot",
    "availability_evidence_missing",
    "availability_expiry_missing",
    "availability_stale",
    "availability_expired_by_admission",
    "availability_unavailable",
    "discovery_evidence_missing",
    "discovery_expiry_missing",
    "discovery_stale",
    "discovery_expired_by_admission",
    "resource_unavailable",
]


def to_epoch(value):
    """Epoch seconds from int/float/ISO string/datetime, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        epoch = value.timestamp()
        return epoch if epoch >= 0 else None
    if isinstance(value, int):
        # Keep ints as ints: float() would overflow on huge values
        # that should still classify (e.g. future_evaluation).
        return value if value >= 0 else None
    if isinstance(value, float):
        return value if math.isfinite(value) and value >= 0 else None
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _numeric_epoch(value):
    """Epoch seconds from numbers only (ISO strings are not numeric).

    Evaluation/expiry timestamps come from the Allocist snapshot
    in epoch seconds; only the admission clock (`now`) may arrive
    as an ISO string or datetime from the host boundary.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return value if math.isfinite(value) and value >= 0 else None
    return None


def valid_policy(max_age_seconds):
    """True iff the configured age bound is a true int >= 0."""
    return (
        isinstance(max_age_seconds, int)
        and not isinstance(max_age_seconds, bool)
        and max_age_seconds >= 0
    )


def evaluate_freshness(
    *,
    max_age_seconds,
    evaluation_time,
    admission_time,
    availability,
    discovery,
    operator_list=None,
    resource=None,
):
    """Return (outcome, reasons) for one admission/dispatch check.

    `admission_time` may be an ISO string (Factorist `now`) or
    epoch seconds. `availability`/`discovery` are the raw state
    entries ({expires_at, value}); identity fields such as
    selection_supported are not judged here. An operator list is
    an additional constraint only: listing a resource never
    substitutes for underlying evidence.
    """
    reasons = []
    admission = to_epoch(admission_time)
    admission_valid = admission is not None
    if not admission_valid:
        reasons.append("admission_time_invalid")
    if not valid_policy(max_age_seconds):
        reasons.append("freshness_policy_missing")
    evaluation = _numeric_epoch(evaluation_time)
    eval_valid = evaluation is not None
    if not eval_valid:
        reasons.append("evaluation_time_invalid")

    if eval_valid and admission_valid:
        if evaluation > admission:
            reasons.append("future_evaluation")
        elif valid_policy(max_age_seconds) and admission - evaluation > max_age_seconds:
            reasons.append("stale_snapshot")

    for kind, entry in (("availability", availability), ("discovery", discovery)):
        if not isinstance(entry, dict):
            reasons.append(f"{kind}_evidence_missing")
            continue
        expires = _numeric_epoch(entry.get("expires_at"))
        if expires is None:
            reasons.append(f"{kind}_expiry_missing")
        elif eval_valid:
            if expires <= evaluation:
                reasons.append(f"{kind}_stale")
            elif admission_valid and expires <= admission:
                reasons.append(f"{kind}_expired_by_admission")
        if kind == "availability" and entry.get("value") != "ready":
            reasons.append("availability_unavailable")

    if operator_list is not None and (
        not isinstance(operator_list, list) or resource not in operator_list
    ):
        reasons.append("resource_unavailable")

    ordered = [r for r in PRECEDENCE if r in reasons]
    ordered += [r for r in dict.fromkeys(reasons) if r not in PRECEDENCE]
    return ("deny" if ordered else "admit_candidate"), ordered
