"""Operations view over the same durable store (P10).

Conversation and operations are two views of one authorized state:
both read the same facts at the same head sequence and submit the
same versioned commands. The dashboard computes the seven trial
dimensions over a disclosed cohort/window, every aggregate can
drill down to its source rows, and a single trace walks
request -> plan/grants -> work -> admission -> attempt ->
verification -> acceptance. Pause/resume controls accept an
expected head sequence so stale views fail instead of acting on
outdated state.
"""

import json

from .admission import AdmissionService
from .measurements import MeasurementService, summarize_dimensions, token_totals
from .store import (
    InvalidPayload,
    NotFound,
    StaleVersion,
    authorize,
    format_time,
    parse_time,
)

OUTCOMES = ("all", "accepted", "rejected", "unresolved")


class OperationsService:
    def __init__(self, store):
        self.store = store
        self.admission = AdmissionService(store, None, {})
        self.measurements = MeasurementService(store)

    def _scoped_product(self, actor, product_id, now, command_label):
        if product_id not in actor.products:
            raise self.store._deny(
                actor, command_label, now, NotFound(f"product {product_id} not found")
            )
        try:
            authorize(actor, "read_request", product_id, now)
        except Exception as exc:
            raise self.store._deny(actor, command_label, now, exc) from exc

    def _load_rows(self, product_id, window_start, window_end):
        store = self.store
        return {
            "attempts": store.list_product_rows("attempts", product_id, window_start, window_end),
            "verifications": store.list_product_rows("verifications", product_id, window_start, window_end),
            "acceptances": store.list_product_rows("acceptances", product_id, window_start, window_end),
            "evaluations": store.list_product_rows("evaluations", product_id, window_start, window_end),
            "observations": store.list_product_rows("observations", product_id, window_start, window_end),
            "requests": store.list_product_rows("requests", product_id, window_start, window_end),
            "admissions": store.list_product_rows("admissions", product_id, window_start, window_end),
            "facts": store.list_fact_rows(
                ("stop_requested", "pause_set", "pause_cleared", "attempt_reconciled"),
                product_id,
                window_start,
                window_end,
            ),
        }

    @staticmethod
    def _categorize(attempt, accepted_ids):
        if attempt["attempt_id"] in accepted_ids:
            return "accepted"
        if attempt.get("state") in ("prepared", "held"):
            return "unresolved"
        return "rejected"

    def dashboard(self, actor, product_id, window_start, window_end, now,
                  staffed_hours=None, outcome="all"):
        if outcome not in OUTCOMES:
            raise self.store._deny(
                actor, f"dashboard:{product_id}", now,
                InvalidPayload(f"outcome filter must be one of {OUTCOMES}"),
            )
        self._scoped_product(actor, product_id, now, f"dashboard:{product_id}")
        start = parse_time(window_start)
        end = parse_time(window_end)
        if not start < end:
            raise self.store._deny(
                actor, f"dashboard:{product_id}", now,
                InvalidPayload("window start must be before window end"),
            )
        rows = self._load_rows(product_id, window_start, window_end)
        for observation in rows["observations"]:
            observation["metrics"] = json.loads(observation["metrics_json"])
            del observation["metrics_json"]
        accepted_ids = {a["attempt_id"] for a in rows["acceptances"]}
        if outcome != "all":
            keep = {
                a["attempt_id"]
                for a in rows["attempts"]
                if self._categorize(a, accepted_ids) == outcome
            }
            rows = {
                **rows,
                "attempts": [a for a in rows["attempts"] if a["attempt_id"] in keep],
                "verifications": [v for v in rows["verifications"] if v["attempt_id"] in keep],
                "acceptances": [a for a in rows["acceptances"] if a["attempt_id"] in keep],
            }
            keep_requests = {
                a["request_id"] for a in rows["attempts"]
            }
            rows["observations"] = [
                o
                for o in rows["observations"]
                if o.get("attempt_id") in keep
                or (o.get("attempt_id") is None and o["request_id"] in keep_requests)
            ]
        return {
            "product_id": product_id,
            "window": {
                "start": format_time(start),
                "end": format_time(end),
                "exclusive_end": True,
            },
            "filters": {"outcome": outcome},
            "head_sequence": self.store.head_sequence(),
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
                "evaluations": len(rows["evaluations"]),
            },
        }

    def drill_down(self, actor, metric, product_id, window_start, window_end, now):
        self._scoped_product(actor, product_id, now, f"drill:{metric}")
        rows = self._load_rows(product_id, window_start, window_end)
        attempts = {a["attempt_id"]: a for a in rows["attempts"]}

        def slim(kind, row, id_key):
            return {
                "kind": kind,
                "id": row[id_key],
                "request_id": row.get("request_id"),
                "attempt_id": row.get("attempt_id") or row.get("attempt_id"),
                "created_at": row.get("created_at"),
                "state": row.get("state"),
                "result": row.get("result") or row.get("outcome"),
            }

        if metric == "quality.first_pass_rate":
            first = {}
            for v in sorted(rows["verifications"], key=lambda r: r.get("created_at") or ""):
                first.setdefault(v["attempt_id"], v)
            selected = list(first.values())
            return {"metric": metric, "rows": [slim("verification", v, "verification_id") for v in selected]}
        if metric == "quality.rework_rate":
            counts = {}
            for v in rows["verifications"]:
                counts[v["attempt_id"]] = counts.get(v["attempt_id"], 0) + 1
            selected = [v for v in rows["verifications"] if counts[v["attempt_id"]] >= 2]
            return {"metric": metric, "rows": [slim("verification", v, "verification_id") for v in selected]}
        if metric == "governance.denied_evaluations":
            selected = [
                e for e in rows["evaluations"]
                if e.get("outcome") != "selected" or e.get("admission_reason")
            ]
            return {"metric": metric, "rows": [slim("evaluation", e, "evaluation_id") for e in selected]}
        if metric == "governance.substitutions":
            selected = [
                a for a in rows["attempts"]
                if "model_substitution" in str(a.get("hold_reasons_json") or "")
            ]
            return {"metric": metric, "rows": [slim("attempt", a, "attempt_id") for a in selected]}
        if metric == "governance.missing_identity_evidence":
            selected = [a for a in rows["attempts"] if a.get("identity_evidence") != "present"]
            return {"metric": metric, "rows": [slim("attempt", a, "attempt_id") for a in selected]}
        if metric == "reliability.unresolved_rate":
            selected = [a for a in rows["attempts"] if a.get("state") in ("prepared", "held")]
            return {"metric": metric, "rows": [slim("attempt", a, "attempt_id") for a in selected]}
        if metric == "reliability.duplicate_launches":
            per_admission = {}
            for a in rows["attempts"]:
                if a.get("admission_id"):
                    per_admission.setdefault(a["admission_id"], []).append(a)
            selected = [
                a
                for group in per_admission.values()
                if len(group) > 1
                for a in sorted(group, key=lambda r: r["attempt_id"])[1:]
            ]
            return {"metric": metric, "rows": [slim("attempt", a, "attempt_id") for a in selected]}
        if metric == "productivity.accepted":
            return {"metric": metric, "rows": [slim("acceptance", a, "acceptance_id") for a in rows["acceptances"]]}
        raise self.store._deny(
            actor, f"drill:{metric}", now,
            InvalidPayload(f"unknown drill-down metric {metric!r}"),
        )

    def trace_attempt(self, actor, attempt_id, now):
        """Walk one attempt's full evidence chain (uniform not-found)."""
        attempt = self.store.get_attempt(actor, attempt_id, now)
        request_id = attempt["request_id"]
        request = self.store.get_request(actor, request_id, now)
        plan = self.store.get_plan(actor, attempt["plan_id"], now)
        grants = [
            g for g in plan["grants"]
        ]
        work_items = [
            w for w in plan["work_items"] if w["work_id"] == attempt["work_id"]
        ]
        admission = None
        if attempt.get("admission_id"):
            try:
                admission = self.store.get_admission(actor, attempt["admission_id"], now)
            except Exception:
                admission = None
        verifications = [
            self.store.get_verification(actor, v["verification_id"], now)
            for v in self.store.list_product_rows("verifications", attempt["product_id"])
            if v["attempt_id"] == attempt_id
        ]
        acceptance = self.store.get_acceptance_by_attempt(actor, attempt_id, now)
        return {
            "request": request,
            "plan": plan,
            "grants": grants,
            "work_items": work_items,
            "admission": admission,
            "attempt": attempt,
            "verifications": verifications,
            "acceptance": acceptance,
            "release": "disabled",
            "head_sequence": self.store.head_sequence(),
        }

    def conversation_view(self, actor, request_id, now):
        request = self.store.get_request(actor, request_id, now)
        return {
            "request": request,
            "messages": self.store.list_messages(actor, request_id, now),
            "proposals": self.store.list_proposals(actor, request_id, now),
            "head_sequence": self.store.head_sequence(),
        }

    def pause(self, actor, command_id, product_id, paused, now,
              expected_head_sequence=None, reason=None):
        if expected_head_sequence is not None:
            head = self.store.head_sequence()
            if expected_head_sequence != head:
                raise self.store._deny(
                    actor, command_id, now,
                    StaleVersion(
                        f"stale view: head sequence {head}, expected {expected_head_sequence}",
                        current_version=head,
                    ),
                )
        return self.admission.set_pause(
            actor, command_id, product_id, paused, now, reason=reason
        )
