"""MD03: protected offline mediation opening/validation path.

Host-controlled validation in front of the MD02 ledger. The caller
payload is frozen (deep-copied, unknown/trust keys rejected) before
any check runs. Authority comes from protected records only: the
run-approval grant, the admission/reservation rows, the plan
revision digests, the host adapter binding, and a typed fact from
the host-injected evidence resolver. Real (opaque) adapters are
never accepted on this path; only a mediated host binding matched
exactly by an independently resolved synthetic route fact succeeds.
No dispatch is enabled here (MD05 owns serialized delivery).
"""

from __future__ import annotations

import copy
import re
from datetime import timedelta

from .entitlement import applicable_windows, normalize_allowance_policy
from .evidence_resolver import resolve_fact
from .execution import HostAdapterBinding
from .store import (
    AdmissionDenied,
    InvalidPayload,
    NotFound,
    format_time,
    payload_digest,
    parse_time,
)

FORBIDDEN_KEY_RE = re.compile(
    r"(override|trust|redirect|batch|retry|fallback|bypass|allow[_-]?unverified|force)",
    re.IGNORECASE,
)
_HEX64 = re.compile(r"[0-9a-f]{64}")
REQUIRED_BINDING_FIELDS = {
    "destination_id", "destination_digest", "model_id", "model_variant",
    "account_ref", "account_class", "charge_amount",
    "mediation_exclusive", "launcher_agent", "adapter_executable",
    "adapter_version",
}
SYNTHETIC_AUTHORITY = "synthetic_host"


def _deny(reason, detail=""):
    return AdmissionDenied(detail or reason, reason=reason)


class FrozenOpenPayload:
    """Immutable snapshot of a caller payload plus its digest."""

    def __init__(self, payload, digest):
        self.payload = payload
        self.digest = digest


class MediationService:
    def __init__(self, store, host_binding, resolver=None):
        self.store = store
        self.host_binding = host_binding
        self.resolver = resolver if resolver is not None else store._evidence_resolver

    # -- freeze -----------------------------------------------------
    def freeze(self, payload):
        if not isinstance(payload, dict):
            raise InvalidPayload("payload must be an object")
        frozen = copy.deepcopy(payload)

        def _check(obj, path="payload"):
            if isinstance(obj, dict):
                for key, value in obj.items():
                    if not isinstance(key, str):
                        raise InvalidPayload(f"{path} keys must be strings")
                    if FORBIDDEN_KEY_RE.search(key):
                        raise _deny(
                            "caller_trust_flag_rejected",
                            f"caller-controlled trust key rejected: {path}.{key}",
                        )
                    _check(value, f"{path}.{key}")
            elif isinstance(obj, list):
                for i, value in enumerate(obj):
                    _check(value, f"{path}[{i}]")

        _check(frozen)
        return FrozenOpenPayload(frozen, payload_digest(frozen, 0))

    # -- validation -------------------------------------------------
    def validate_open(self, frozen, now):
        """Validate a frozen payload against protected records.

        Returns the store-open payload on success; raises
        AdmissionDenied/InvalidPayload before any ledger write.
        """
        payload = frozen.payload
        required = {
            "generation_id", "trial_ref", "approval_ref", "product_id",
            "plan_revision_digest", "policy_digest", "admission_id",
            "reservation_id", "allowance_key", "window_key",
            "destination_id", "destination_digest", "model_id",
            "model_variant", "account_ref", "binding_ref",
        }
        missing = required - set(payload)
        if missing:
            raise InvalidPayload(f"mediation open payload missing fields: {sorted(missing)}")
        for field in required:
            value = payload[field]
            if not (isinstance(value, str) and value.strip()) or len(value) > 512:
                raise InvalidPayload(f"{field} must be a non-empty bounded string")
        for field in ("plan_revision_digest", "policy_digest", "destination_digest"):
            if not _HEX64.fullmatch(payload[field]):
                raise InvalidPayload(f"{field} must be a 64-char lowercase hex digest")
        if isinstance(self.host_binding, HostAdapterBinding):
            binding = self.host_binding
        else:
            raise _deny("fanout_unenforceable", "host adapter binding missing or malformed")
        if binding.fanout_enforcement != "mediated":
            raise _deny(
                "fanout_unenforceable",
                f"mediation requires mediated host binding, got {binding.fanout_enforcement!r}",
            )
        conn = self.store._conn
        admission = conn.execute(
            "SELECT * FROM admissions WHERE admission_id = ?", (payload["admission_id"],),
        ).fetchone()
        if admission is None:
            raise NotFound(f"admission {payload['admission_id']} not found")
        reservation = conn.execute(
            "SELECT * FROM allowance_reservations WHERE reservation_id = ?",
            (payload["reservation_id"],),
        ).fetchone()
        if reservation is None:
            raise _deny("mediation_scope_mismatch", "reservation not found")
        if (
            reservation["admission_id"] != payload["admission_id"]
            or reservation["allowance_key"] != payload["allowance_key"]
            or reservation["window_key"] != payload["window_key"]
            or admission["product_id"] != payload["product_id"]
        ):
            raise _deny("mediation_scope_mismatch", "admission/reservation scope mismatch")
        plan = conn.execute(
            "SELECT * FROM plans WHERE plan_id = ?", (admission["plan_id"],),
        ).fetchone()
        if plan is None:
            raise _deny("missing_owner_decision", "plan revision not found")
        if plan["plan_digest"] != payload["plan_revision_digest"]:
            raise _deny("mediation_scope_mismatch", "plan revision digest mismatch")
        if not plan["allowance_policy_json"]:
            raise _deny("missing_owner_decision", "plan has no allowance policy (exempt plans cannot open mediation)")
        if plan["allowance_policy_digest"] != payload["policy_digest"]:
            raise _deny("mediation_scope_mismatch", "policy digest mismatch")

        # Owner decision: latest run-approval grant for this plan/work.
        grant = conn.execute(
            "SELECT * FROM grants WHERE plan_id = ? AND work_id = ? AND kind = 'run'"
            " ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (admission["plan_id"], admission["work_id"]),
        ).fetchone()
        if grant is None:
            raise _deny("missing_owner_decision", "no run-approval grant for plan/work")
        approval_time = parse_time(grant["created_at"])
        expiry = approval_time + timedelta(hours=24)

        # Attempt completion closes the window earlier than +24h.
        attempt = conn.execute(
            "SELECT state, finished_at FROM attempts WHERE admission_id = ?"
            " ORDER BY created_at DESC LIMIT 1",
            (payload["admission_id"],),
        ).fetchone()
        if attempt is not None and attempt["finished_at"]:
            raise _deny("stale_generation", "attempt already completed for this admission")
        if attempt is not None and attempt["state"] in (
            "completed", "failed", "accepted", "rejected",
        ):
            raise _deny("stale_generation", "attempt already completed for this admission")

        now_dt = parse_time(now)
        if now_dt >= expiry:
            raise _deny("stale_generation", "owner approval +24h window expired (exclusive)")
        if now_dt < parse_time(admission["created_at"]):
            raise _deny("stale_generation", "decision time precedes admission")
        if (
            reservation["external_observed_at"] is not None
            and int(reservation["external_observed_at"]) > int(now_dt.timestamp())
        ):
            raise _deny("stale_evidence", "reservation evidence observed in the future")

        # Every applicable window must be covered by the reservation.
        import json as _json

        stored_policy = _json.loads(plan["allowance_policy_json"])
        normalized = normalize_allowance_policy(
            stored_policy,
            approved_budget_digest=plan["budget_digest"],
            approved_currency="USD",
        )
        applicable_keys = {
            w["key"] for w in applicable_windows(normalized, int(now_dt.timestamp()))
        }
        if not applicable_keys:
            raise _deny("missing_window_coverage", "no applicable allowance window at decision time")
        reserved_keys = set()
        for entry in _json.loads(reservation["windows_json"] or "[]"):
            if isinstance(entry, dict) and entry.get("key"):
                reserved_keys.add(entry["key"])
        if not applicable_keys.issubset(reserved_keys) or reservation["window_key"] not in applicable_keys:
            raise _deny(
                "missing_window_coverage",
                f"reservation windows {sorted(reserved_keys)} do not cover applicable {sorted(applicable_keys)}",
            )

        # Independently bound route fact via the typed resolver.
        resolved = resolve_fact(
            kind="mediation_route_binding",
            scope={"product_id": payload["product_id"], "plan_id": admission["plan_id"]},
            reference={"source_id": payload["binding_ref"]},
            now=now,
            resolver=self.resolver,
        )
        if resolved.get("status") != "resolved":
            raise _deny(
                "route_binding_unresolved",
                f"route binding unresolved: {resolved.get('reason')}",
            )
        if resolved.get("source_authority") != SYNTHETIC_AUTHORITY:
            raise _deny(
                "fanout_unenforceable",
                "only synthetic host bindings may succeed on the offline mediation path",
            )
        fields = resolved.get("fields") or {}
        missing_fields = REQUIRED_BINDING_FIELDS - set(fields)
        if missing_fields:
            raise _deny("route_binding_unresolved", f"binding fact missing fields: {sorted(missing_fields)}")
        expected = {
            "destination_id": payload["destination_id"],
            "destination_digest": payload["destination_digest"],
            "model_id": payload["model_id"],
            "model_variant": payload["model_variant"],
            "account_ref": payload["account_ref"],
            "launcher_agent": binding.launcher_agent,
            "adapter_executable": binding.adapter_executable,
            "adapter_version": binding.adapter_version,
        }
        mismatched = [k for k, v in expected.items() if fields.get(k) != v]
        if mismatched:
            raise _deny("mismatched_route", f"route binding mismatch on: {sorted(mismatched)}")
        if fields.get("account_class") != "free_synthetic":
            raise _deny("mismatched_route", "account is not a free synthetic account")
        if fields.get("charge_amount") != 0:
            raise _deny("charge_not_zero", "zero additional charge guarantee violated")
        if fields.get("mediation_exclusive") is not True:
            raise _deny("fanout_unenforceable", "mediation exclusivity not independently verified")
        if admission["account"] != payload["account_ref"]:
            raise _deny("mediation_scope_mismatch", "account does not match admission account")

        route_digest = payload_digest(
            {
                "destination_id": payload["destination_id"],
                "destination_digest": payload["destination_digest"],
                "model_id": payload["model_id"],
                "model_variant": payload["model_variant"],
                "account_ref": payload["account_ref"],
                "launcher_agent": binding.launcher_agent,
                "adapter_executable": binding.adapter_executable,
                "adapter_version": binding.adapter_version,
            },
            0,
        )
        return {
            "generation_id": payload["generation_id"],
            "trial_ref": payload["trial_ref"],
            "approval_ref": payload["approval_ref"],
            "product_id": payload["product_id"],
            "plan_revision_digest": payload["plan_revision_digest"],
            "policy_digest": payload["policy_digest"],
            "admission_id": payload["admission_id"],
            "reservation_id": payload["reservation_id"],
            "allowance_key": payload["allowance_key"],
            "window_key": payload["window_key"],
            "route_digest": route_digest,
            "expires_at": format_time(expiry),
            "_frozen_digest": frozen.digest,
            "_binding_source_id": resolved.get("source_id"),
        }

    def prepare_open(self, payload):
        return self.freeze(payload)

    def open_generation(self, actor, command_id, frozen_or_payload, now):
        frozen = (
            frozen_or_payload
            if isinstance(frozen_or_payload, FrozenOpenPayload)
            else self.freeze(frozen_or_payload)
        )
        binding = self.validate_open(frozen, now)
        binding.pop("_frozen_digest", None)
        binding.pop("_binding_source_id", None)
        return self.store.open_mediation_generation(actor, command_id, binding, now)

    def _revalidate_route(self, payload, admission, now):
        """Re-resolve the route fact and recompute its digest (MD05)."""
        if not isinstance(self.host_binding, HostAdapterBinding) or \
                self.host_binding.fanout_enforcement != "mediated":
            raise _deny("fanout_unenforceable", "mediation requires mediated host binding")
        resolved = resolve_fact(
            kind="mediation_route_binding",
            scope={"product_id": payload["product_id"], "plan_id": admission["plan_id"]},
            reference={"source_id": payload["binding_ref"]},
            now=now,
            resolver=self.resolver,
        )
        if resolved.get("status") != "resolved":
            raise _deny("route_binding_unresolved",
                        f"route binding unresolved: {resolved.get('reason')}")
        if resolved.get("source_authority") != SYNTHETIC_AUTHORITY:
            raise _deny("fanout_unenforceable",
                        "only synthetic host bindings may succeed on the offline mediation path")
        fields = resolved.get("fields") or {}
        if REQUIRED_BINDING_FIELDS - set(fields):
            raise _deny("route_binding_unresolved", "binding fact missing fields")
        binding = self.host_binding
        expected = {
            "destination_id": payload["destination_id"],
            "destination_digest": payload["destination_digest"],
            "model_id": payload["model_id"],
            "model_variant": payload["model_variant"],
            "account_ref": payload["account_ref"],
            "launcher_agent": binding.launcher_agent,
            "adapter_executable": binding.adapter_executable,
            "adapter_version": binding.adapter_version,
        }
        mismatched = [k for k, v in expected.items() if fields.get(k) != v]
        if mismatched:
            raise _deny("mismatched_route", f"route binding mismatch on: {sorted(mismatched)}")
        if fields.get("account_class") != "free_synthetic":
            raise _deny("mismatched_route", "account is not a free synthetic account")
        if fields.get("charge_amount") != 0:
            raise _deny("charge_not_zero", "zero additional charge guarantee violated")
        if fields.get("mediation_exclusive") is not True:
            raise _deny("fanout_unenforceable", "mediation exclusivity not independently verified")
        return payload_digest(expected, 0)

    def begin_send(self, actor, command_id, payload, now):
        """Revalidate route/windows, then persist the send-start marker.

        The caller performs the sink crossing only after this returns;
        no external response is awaited inside a database transaction
        (the marker transaction commits before any crossing).
        """
        frozen = self.freeze(payload)
        body = frozen.payload
        for field in ("generation_id", "request_id", "product_id", "destination_id",
                      "destination_digest", "model_id", "model_variant",
                      "account_ref", "binding_ref"):
            if not (isinstance(body.get(field), str) and body[field].strip()):
                raise InvalidPayload(f"{field} must be a non-empty string")
        conn = self.store._conn
        gen = conn.execute(
            "SELECT * FROM mediation_generations WHERE generation_id = ?",
            (body["generation_id"],),
        ).fetchone()
        if gen is None:
            raise NotFound(f"mediation generation {body['generation_id']} not found")
        admission = conn.execute(
            "SELECT * FROM admissions WHERE admission_id = ?", (gen["admission_id"],),
        ).fetchone()
        if admission is None:
            raise _deny("mediation_scope_mismatch", "generation admission missing")
        if parse_time(now) >= parse_time(gen["expires_at"]):
            raise _deny("expired", "mediation generation expired (exclusive)")
        route_digest = self._revalidate_route(body, admission, now)
        if route_digest != gen["route_digest"]:
            raise _deny("mismatched_route", "effective route changed since opening")
        # Window recheck at crossing time.
        import json as _json

        plan = conn.execute(
            "SELECT * FROM plans WHERE plan_id = ?", (admission["plan_id"],),
        ).fetchone()
        reservation = conn.execute(
            "SELECT * FROM allowance_reservations WHERE reservation_id = ?",
            (gen["reservation_id"],),
        ).fetchone()
        if plan is None or reservation is None or not plan["allowance_policy_json"]:
            raise _deny("missing_window_coverage", "plan/reservation window evidence missing")
        normalized = normalize_allowance_policy(
            _json.loads(plan["allowance_policy_json"]),
            approved_budget_digest=plan["budget_digest"],
            approved_currency="USD",
        )
        applicable_keys = {
            w["key"] for w in applicable_windows(normalized, int(parse_time(now).timestamp()))
        }
        try:
            entries = _json.loads(reservation["windows_json"] or "[]")
        except ValueError:
            entries = []
        reserved_keys = {
            e["key"] for e in entries if isinstance(e, dict) and isinstance(e.get("key"), str)
        }
        if not applicable_keys or not applicable_keys.issubset(reserved_keys):
            raise _deny("missing_window_coverage",
                        "applicable windows not covered at send time")
        return self.store.begin_mediation_send(
            actor, command_id,
            {"generation_id": body["generation_id"],
             "request_id": body["request_id"],
             "product_id": body["product_id"]},
            now,
        )

    def complete_send(self, actor, command_id, payload, now):
        return self.store.complete_mediation_send(actor, command_id, payload, now)

    def release_request(self, actor, command_id, payload, now):
        """Release only on an independently resolved no-start fact."""
        frozen = self.freeze(payload)
        body = frozen.payload
        for field in ("generation_id", "request_id", "product_id", "proof_ref"):
            if not (isinstance(body.get(field), str) and body[field].strip()):
                raise InvalidPayload(f"{field} must be a non-empty string")
        conn = self.store._conn
        gen = conn.execute(
            "SELECT * FROM mediation_generations WHERE generation_id = ?",
            (body["generation_id"],),
        ).fetchone()
        if gen is None:
            raise NotFound(f"mediation generation {body['generation_id']} not found")
        admission = conn.execute(
            "SELECT * FROM admissions WHERE admission_id = ?", (gen["admission_id"],),
        ).fetchone()
        if admission is None:
            raise _deny("mediation_scope_mismatch", "generation admission missing")
        resolved = resolve_fact(
            kind="mediation_no_start",
            scope={"product_id": body["product_id"], "plan_id": admission["plan_id"]},
            reference={"source_id": body["proof_ref"]},
            now=now,
            resolver=self.resolver,
        )
        if resolved.get("status") != "resolved":
            raise _deny("nonstart_unproven",
                        f"no-start proof unresolved: {resolved.get('reason')}")
        fields = resolved.get("fields") or {}
        if (
            fields.get("generation_id") != body["generation_id"]
            or fields.get("request_id") != body["request_id"]
            or fields.get("no_start") is not True
        ):
            raise _deny("nonstart_unproven", "no-start fact does not bind this request")
        proof_digest = payload_digest(
            {"generation_id": body["generation_id"], "request_id": body["request_id"],
             "source_id": resolved.get("source_id"),
             "source_content_digest": resolved.get("source_content_digest")}, 0)
        return self.store.release_mediation_request(
            actor, command_id,
            {"generation_id": body["generation_id"],
             "request_id": body["request_id"],
             "product_id": body["product_id"],
             "proof_digest": proof_digest},
            now,
        )
