"""Operational measurements: normalization, recording, aggregation (P09).

Values keep their evidence status — measured, estimated,
unavailable (expected but absent), or unsupported (the source
cannot supply it) — with unit, scope, source, and observation
time. Adapter semantics are preserved: Codex reasoning is a
subset of output, Claude model rows overlap the main-loop total
and are never summed with it, OpenCode usage is final-message
partial scope. Unknown usage is never treated as zero, mirrored
counters are never double-counted, and incomparable scopes stay
separate in every aggregate.
"""

import json
import math
import statistics

from .store import InvalidPayload, StoreError, authorize, format_time, parse_time

METRIC_STATUSES = {"measured", "estimated", "unavailable", "unsupported"}
TOKEN_METRICS = [
    "input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
    "total_tokens_reported",
    "computed_total_tokens",
    "context_occupancy_tokens",
    "charge",
    "entitlement_consumed",
]


def _metric(value, status, unit, scope, source, observed_at, reason=None, method=None):
    entry = {
        "value": value,
        "status": status,
        "unit": unit,
        "scope": scope,
        "source": source,
        "observed_at": observed_at,
    }
    if reason is not None:
        entry["reason"] = reason
    if method is not None:
        entry["method"] = method
    return entry


def _valid_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def normalize_worker_usage(usage, adapter_kind, observed_at):
    """Normalize a Delegist worker_usage report into metric entries.

    Returns (metrics, completeness). Adapter semantics follow the
    pinned worker-usage contract: Codex reasoning is included in
    output, Claude reasoning is unavailable and model rows overlap
    the main-loop total, OpenCode output excludes reasoning and
    its scope is the final message only.
    """
    adapter_kind = (adapter_kind or "unknown").lower()
    scope_base = f"{adapter_kind}:prompt"
    metrics = {}
    if not isinstance(usage, dict) or usage.get("completeness") == "unavailable":
        omitted = usage.get("omitted") if isinstance(usage, dict) else None
        reason = f"usage_unavailable:{omitted}" if omitted else "usage_unavailable"
        for name in TOKEN_METRICS:
            if name in ("charge", "entitlement_consumed"):
                continue
            metrics[name] = _metric(
                None, "unavailable", "token",
                scope_base, "delegist-report", observed_at, reason=reason,
            )
        metrics["charge"] = _metric(
            None, "unsupported", "currency", scope_base, "delegist-report",
            observed_at, reason="not_in_worker_usage",
        )
        metrics["entitlement_consumed"] = _metric(
            None, "unsupported", "count", scope_base, "delegist-report",
            observed_at, reason="not_in_worker_usage",
        )
        return metrics, "unavailable"
    if usage.get("completeness") == "invalid_metadata":
        for name in TOKEN_METRICS:
            if name in ("charge", "entitlement_consumed"):
                continue
            metrics[name] = _metric(
                None, "unavailable", "token",
                scope_base, "delegist-report", observed_at, reason="invalid_metadata",
            )
        metrics["charge"] = _metric(
            None, "unsupported", "currency", scope_base, "delegist-report",
            observed_at, reason="not_in_worker_usage",
        )
        metrics["entitlement_consumed"] = _metric(
            None, "unsupported", "count", scope_base, "delegist-report",
            observed_at, reason="not_in_worker_usage",
        )
        return metrics, "invalid_metadata"

    prompt = usage.get("prompt_usage") if isinstance(usage.get("prompt_usage"), dict) else {}
    counts = prompt.get("counts") if isinstance(prompt.get("counts"), dict) else prompt
    scope = prompt.get("scope") or scope_base
    semantics = prompt.get("output")
    if semantics not in ("includes_reasoning", "excludes_reasoning"):
        semantics = "excludes_reasoning" if adapter_kind == "opencode" else "includes_reasoning"

    def counter(name, source_name, out_name, unit="token", extra_scope=""):
        raw = counts.get(source_name, None)
        if _valid_count(raw):
            metrics[out_name] = _metric(
                raw, "measured", unit, f"{scope}{extra_scope}",
                "delegist-report", observed_at,
            )
            return raw
        reason = "invalid_counter" if raw is not None else "not_reported"
        metrics[out_name] = _metric(
            None, "unavailable", unit, f"{scope}{extra_scope}",
            "delegist-report", observed_at, reason=reason,
        )
        return None

    fresh = counter("input_tokens", "input_tokens", "input_tokens")
    cache_read = counter("cache_read_tokens", "cached_input_tokens", "cache_read_tokens")
    cache_write = counter("cache_write_tokens", "cache_write_tokens", "cache_write_tokens")
    output = counter("output_tokens", "output_tokens", "output_tokens")
    reasoning_suffix = ":subset-of-output" if semantics == "includes_reasoning" else ":exclusive"
    reasoning = counter(
        "reasoning_tokens", "reasoning_tokens", "reasoning_tokens",
        extra_scope=reasoning_suffix,
    )
    counter("total_tokens_reported", "total_tokens", "total_tokens_reported")

    components = [fresh, cache_read, cache_write, output]
    if semantics == "excludes_reasoning":
        # A total that excludes reasoning from output must include the
        # reasoning counter; without it the sum would undercount.
        components.append(reasoning)
    if all(v is not None for v in components):
        metrics["computed_total_tokens"] = _metric(
            sum(components), "measured", "token", scope,
            "derived:within-scope-sum", observed_at,
            method="fresh+cache_read+cache_write+output"
            + ("+reasoning" if semantics == "excludes_reasoning" else "")
            + " within one declared scope",
        )
    else:
        metrics["computed_total_tokens"] = _metric(
            None, "unavailable", "token", scope, "derived:within-scope-sum",
            observed_at, reason="components_unavailable",
        )
    metrics["context_occupancy_tokens"] = _metric(
        None, "unsupported", "token", scope, "delegist-report", observed_at,
        reason="not_in_worker_usage",
    )
    metrics["charge"] = _metric(
        None, "unsupported", "currency", scope, "delegist-report", observed_at,
        reason="not_in_worker_usage",
    )
    metrics["entitlement_consumed"] = _metric(
        None, "unsupported", "count", scope, "delegist-report", observed_at,
        reason="not_in_worker_usage",
    )

    # Claude-style per-model rows: a separate, overlapping scope that
    # is never merged with the main-loop aggregate above.
    for row in usage.get("model_usage") or []:
        if not isinstance(row, dict):
            continue
        model = row.get("model")
        row_counts = row.get("counts") if isinstance(row.get("counts"), dict) else row
        if not isinstance(model, str) or not isinstance(row_counts, dict):
            continue
        for source_name, out_name in (
            ("input_tokens", "input_tokens"),
            ("cached_input_tokens", "cache_read_tokens"),
            ("cache_write_tokens", "cache_write_tokens"),
            ("output_tokens", "output_tokens"),
            ("reasoning_tokens", "reasoning_tokens"),
            ("total_tokens", "total_tokens_reported"),
        ):
            raw = row_counts.get(source_name)
            key = f"model:{model}:{out_name}"
            if _valid_count(raw):
                metrics[key] = _metric(
                    raw, "measured", "token", f"{scope}:model-rows",
                    "delegist-report", observed_at,
                )
            else:
                metrics[key] = _metric(
                    None, "unavailable", "token", f"{scope}:model-rows",
                    "delegist-report", observed_at,
                    reason="invalid_counter" if raw is not None else "not_reported",
                )
    return metrics, usage.get("completeness") or "partial"


def validate_metrics(metrics):
    if not isinstance(metrics, dict) or not metrics:
        raise InvalidPayload("metrics must be a non-empty object")
    for name, entry in metrics.items():
        if not isinstance(entry, dict):
            raise InvalidPayload(f"metrics.{name} must be an object")
        status = entry.get("status")
        if status not in METRIC_STATUSES:
            raise InvalidPayload(f"metrics.{name}.status is invalid")
        for field in ("unit", "scope", "source", "observed_at"):
            if not (isinstance(entry.get(field), str) and entry[field].strip()):
                raise InvalidPayload(f"metrics.{name}.{field} is required")
        value = entry.get("value")
        if status in ("measured", "estimated"):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
            ):
                raise InvalidPayload(f"metrics.{name}.value must be finite and non-negative for {status}")
            if name.endswith("_tokens") and not isinstance(value, int):
                raise InvalidPayload(f"metrics.{name}.value must be an integer token count")
            if status == "estimated" and not (
                isinstance(entry.get("method"), str) and entry["method"].strip()
            ):
                raise InvalidPayload(f"metrics.{name}.method is required for estimated")
        else:
            if value is not None:
                raise InvalidPayload(f"metrics.{name}.value must be null for {status}")
            if not (isinstance(entry.get("reason"), str) and entry["reason"].strip()):
                raise InvalidPayload(f"metrics.{name}.reason is required for {status}")
    return metrics


def token_totals(observations):
    """Sum counters per (scope, unit); scopes and units never merge."""
    result = {}
    for observation in observations:
        for name, entry in (observation.get("metrics") or {}).items():
            scope = entry.get("scope", "unknown")
            unit = entry.get("unit", "unknown")
            per_scope = result.setdefault(scope, {})
            per_unit = per_scope.setdefault(unit, {})
            bucket = per_unit.setdefault(
                name,
                {
                    "measured_total": 0,
                    "measured_n": 0,
                    "estimated_total": 0,
                    "estimated_n": 0,
                    "unavailable_n": 0,
                    "unsupported_n": 0,
                },
            )
            status = entry.get("status")
            value = entry.get("value")
            if status == "measured" and isinstance(value, (int, float)) and not isinstance(value, bool):
                bucket["measured_total"] += value
                bucket["measured_n"] += 1
            elif status == "estimated" and isinstance(value, (int, float)) and not isinstance(value, bool):
                bucket["estimated_total"] += value
                bucket["estimated_n"] += 1
            elif status == "unavailable":
                bucket["unavailable_n"] += 1
            elif status == "unsupported":
                bucket["unsupported_n"] += 1
    return result


def _ratio(numerator, denominator):
    if not denominator:
        return None
    return numerator / denominator


def summarize_dimensions(rows, staffed_hours=None, now=None, window_seconds=None):
    """Compute trial.md dashboard dimensions over disclosed cohorts."""
    attempts = rows.get("attempts") or []
    verifications = rows.get("verifications") or []
    acceptances = rows.get("acceptances") or []
    evaluations = rows.get("evaluations") or []
    observations = rows.get("observations") or []
    facts = rows.get("facts") or []
    requests = {r["request_id"]: r for r in rows.get("requests") or []}
    admissions = {a["admission_id"]: a for a in rows.get("admissions") or []}
    accepted_count = len(acceptances)

    # Productivity (request creation -> acceptance)
    per_hour = None
    if staffed_hours:
        per_hour = accepted_count / staffed_hours
    acceptance_by_attempt = {a["attempt_id"]: a for a in acceptances}
    durations = []
    for attempt in attempts:
        acc = acceptance_by_attempt.get(attempt["attempt_id"])
        started = (requests.get(attempt["request_id"]) or {}).get("created_at") or attempt.get("created_at")
        if acc and started and acc.get("created_at"):
            durations.append(
                (parse_time(acc["created_at"]) - parse_time(started)).total_seconds()
            )
    median_seconds = statistics.median(durations) if durations else None

    # Economics (measured charges only, grouped by currency unit)
    charge_by_unit = {}
    charge_estimated_by_unit = {}
    for observation in observations:
        entry = (observation.get("metrics") or {}).get("charge")
        if not entry:
            continue
        unit = entry.get("unit")
        if entry.get("status") == "measured" and isinstance(entry.get("value"), (int, float)):
            charge_by_unit[unit] = charge_by_unit.get(unit, 0) + entry["value"]
        elif entry.get("status") == "estimated" and isinstance(entry.get("value"), (int, float)):
            charge_estimated_by_unit[unit] = charge_estimated_by_unit.get(unit, 0) + entry["value"]
    economics = {
        unit: {
            "measured_total": total,
            "per_accepted": (total / accepted_count) if accepted_count else None,
        }
        for unit, total in charge_by_unit.items()
    }

    # Quality
    first_by_attempt = {}
    for verification in sorted(verifications, key=lambda v: v.get("created_at") or ""):
        first_by_attempt.setdefault(verification["attempt_id"], verification)
    first_pass = sum(1 for v in first_by_attempt.values() if v["result"] == "passed")
    attempts_with_verification = len(first_by_attempt)
    counts_by_attempt = {}
    for verification in verifications:
        counts_by_attempt[verification["attempt_id"]] = (
            counts_by_attempt.get(verification["attempt_id"], 0) + 1
        )
    rework = sum(1 for n in counts_by_attempt.values() if n >= 2)
    inconclusive = sum(1 for v in verifications if v["result"] == "inconclusive")

    # Capacity + queue
    slot_seconds = 0.0
    for attempt in attempts:
        if attempt.get("created_at") and attempt.get("finished_at"):
            slot_seconds += (
                parse_time(attempt["finished_at"]) - parse_time(attempt["created_at"])
            ).total_seconds()
    queue_values = [
        (o.get("metrics") or {}).get("queue_ms", {}).get("value")
        for o in observations
        if ((o.get("metrics") or {}).get("queue_ms") or {}).get("status") == "measured"
    ]

    # Governance / reliability
    linked = sum(
        1 for a in attempts if a.get("admission_id") in admissions
    )
    substitutions = sum(
        1
        for a in attempts
        if "model_substitution" in str(a.get("hold_reasons_json") or "")
        or "model_substitution" in str(a.get("hold_reasons") or [])
    )
    missing_proof = sum(
        1
        for a in attempts
        if a.get("identity_evidence") != "present"
        or "missing_identity_evidence" in str(a.get("hold_reasons_json") or "")
    )
    unresolved = [a for a in attempts if a.get("state") in ("prepared", "held")]
    hold_ages = [
        (parse_time(now) - parse_time(a["created_at"])).total_seconds()
        for a in unresolved
        if now and a.get("created_at")
    ]
    oldest_hold = max(hold_ages) if hold_ages else None
    recoveries = []
    for attempt in attempts:
        started = attempt.get("finished_at") or attempt.get("created_at")
        if attempt.get("reconciled_at") and started:
            recoveries.append(
                (
                    parse_time(attempt["reconciled_at"]) - parse_time(started)
                ).total_seconds()
            )
    per_admission = {}
    for attempt in attempts:
        if attempt.get("admission_id"):
            per_admission[attempt["admission_id"]] = per_admission.get(attempt["admission_id"], 0) + 1
    duplicate_launches = sum(max(0, n - 1) for n in per_admission.values())

    interventions = {}
    for fact in facts:
        interventions[fact["kind"]] = interventions.get(fact["kind"], 0) + 1

    return {
        "productivity": {
            "accepted_per_staffed_hour": {
                "value": per_hour,
                "unit": "items/hour",
                "population": accepted_count,
                "reason": None if per_hour is not None else "staffed_hours_unavailable",
            },
            "median_request_to_acceptance_seconds": {
                "value": median_seconds,
                "unit": "second",
                "population": len(durations),
            },
        },
        "economics": {
            "charge_by_currency": economics,
            "estimated_charge_by_currency": charge_estimated_by_unit,
            "accepted_items": accepted_count,
        },
        "quality": {
            "first_pass_rate": {
                "value": _ratio(first_pass, attempts_with_verification),
                "passed": first_pass,
                "population": attempts_with_verification,
            },
            "rework_rate": {
                "value": _ratio(rework, attempts_with_verification),
                "reworked_attempts": rework,
                "population": attempts_with_verification,
            },
            "inconclusive_verifications": inconclusive,
        },
        "capacity": {
            "slot_seconds": slot_seconds,
            "available_slot_seconds": window_seconds,
            "utilization": (slot_seconds / window_seconds) if window_seconds else None,
            "attempts": len(attempts),
            "queue_ms_measured": len(queue_values),
            "queue_ms_mean": (sum(queue_values) / len(queue_values)) if queue_values else None,
        },
        "autonomy": {
            "interventions_by_kind": interventions,
            "human_minutes_per_request": {
                "value": None,
                "reason": "not_recorded",
            },
        },
        "governance": {
            "attempts_linked_to_approval": {
                "value": _ratio(linked, len(attempts)),
                "linked": linked,
                "population": len(attempts),
            },
            "denied_evaluations": sum(
                1
                for e in evaluations
                if e.get("outcome") != "selected" or e.get("admission_reason")
            ),
            "substitutions": substitutions,
            "missing_identity_evidence": missing_proof,
        },
        "reliability": {
            "unresolved_rate": {
                "value": _ratio(len(unresolved), len(attempts)),
                "unresolved": len(unresolved),
                "population": len(attempts),
            },
            "oldest_hold_seconds": oldest_hold,
            "median_recovery_seconds": statistics.median(recoveries) if recoveries else None,
            "duplicate_launches": duplicate_launches,
        },
    }


class MeasurementService:
    def __init__(self, store):
        self.store = store

    def record_observation(self, actor, command_id, payload, now, reason=None):
        validate_metrics(payload.get("metrics") if isinstance(payload, dict) else None)
        return self.store.record_observation(actor, command_id, payload, now, reason=reason)

    def record_worker_observation(self, actor, command_id, attempt, usage, adapter_kind, route, now):
        metrics, completeness = normalize_worker_usage(
            usage, adapter_kind, format_time(now)
        )
        elapsed_ms = None
        if attempt.get("created_at") and attempt.get("finished_at"):
            elapsed_ms = int(
                (
                    parse_time(attempt["finished_at"])
                    - parse_time(attempt["created_at"])
                ).total_seconds()
                * 1000
            )
        return self.record_observation(
            actor,
            command_id,
            {
                "attempt_id": attempt["attempt_id"],
                "request_id": attempt["request_id"],
                "plan_id": attempt["plan_id"],
                "work_id": attempt["work_id"],
                "product_id": attempt["product_id"],
                "role": "worker",
                "actor_id": attempt.get("launched_by"),
                "route": {**route, "usage_completeness": completeness},
                "started_at": attempt.get("created_at"),
                "ended_at": attempt.get("finished_at"),
                "elapsed_ms": elapsed_ms,
                "terminal_reason": attempt.get("receipt_status"),
                "evidence_source": f"delegist-report:{attempt.get('report_ref') or 'missing'}",
                "metrics": metrics,
            },
            now,
        )

    def summarize(self, actor, product_id, window_start, window_end, now, staffed_hours=None):
        try:
            try:
                start = parse_time(window_start)
                end = parse_time(window_end)
            except (ValueError, TypeError) as exc:
                raise InvalidPayload("window bounds must be valid timestamps") from exc
            if not start < end:
                raise InvalidPayload("window start must be before window end")
            if staffed_hours is not None and staffed_hours <= 0:
                raise InvalidPayload("staffed_hours must be positive")
            authorize(actor, "read_request", product_id, now)
        except StoreError as exc:
            raise self.store._deny(actor, f"summarize:{product_id}", now, exc) from exc
        rows = {
            "attempts": self.store.list_product_rows("attempts", product_id, window_start, window_end),
            "verifications": self.store.list_product_rows("verifications", product_id, window_start, window_end),
            "acceptances": self.store.list_product_rows("acceptances", product_id, window_start, window_end),
            "evaluations": self.store.list_product_rows("evaluations", product_id, window_start, window_end),
            "observations": self.store.list_product_rows("observations", product_id, window_start, window_end),
            "requests": self.store.list_product_rows("requests", product_id, window_start, window_end),
            "admissions": self.store.list_product_rows("admissions", product_id, window_start, window_end),
            "facts": self.store.list_fact_rows(
                ("stop_requested", "pause_set", "pause_cleared", "attempt_reconciled"),
                product_id,
                window_start,
                window_end,
            ),
        }
        for observation in rows["observations"]:
            observation["metrics"] = json.loads(observation["metrics_json"])
            del observation["metrics_json"]
        return {
            "product_id": product_id,
            "window": {"start": format_time(start), "end": format_time(end), "exclusive_end": True},
            "dimensions": summarize_dimensions(
                rows,
                staffed_hours=staffed_hours,
                now=now,
                window_seconds=(end - start).total_seconds(),
            ),
            "token_totals": token_totals(rows["observations"]),
            "coverage": {
                "attempts": len(rows["attempts"]),
                "observations": len(rows["observations"]),
                "verifications": len(rows["verifications"]),
                "acceptances": len(rows["acceptances"]),
            },
        }
