"""Host-supplied read-only resolver for immutable scoped facts (P12-TB02).

Default is unavailable. No caller-controlled trust switch, no
real provider integration. Resolvers are injected by the host.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from datetime import datetime, timezone


def _parse_time(value):
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_time(value):
    return _parse_time(value).isoformat(timespec="microseconds").replace("+00:00", "Z")

UNRESOLVED_REASONS = {
    "resolver_unavailable",
    "source_not_found",
    "source_ambiguous",
    "source_digest_mismatch",
    "version_drift",
    "field_mismatch",
    "scope_mismatch",
    "kind_mismatch",
    "cutoff_missing",
    "stale_evidence",
}


@dataclass(frozen=True)
class FactRef:
    kind: str
    scope: Mapping[str, Any]
    reference: Mapping[str, Any]


@dataclass(frozen=True)
class ResolvedFact:
    kind: str
    scope: dict[str, Any]
    subject: dict[str, Any]
    source_authority: str
    source_id: str
    source_revision: str
    source_content_digest: str
    row_locator: str
    normalized_row_digest: str
    observed_at: str
    fields: dict[str, Any]
    resolver_id: str
    resolved_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": "resolved",
            "kind": self.kind,
            "scope": dict(self.scope),
            "subject": dict(self.subject),
            "source_authority": self.source_authority,
            "source_id": self.source_id,
            "source_revision": self.source_revision,
            "source_content_digest": self.source_content_digest,
            "row_locator": self.row_locator,
            "normalized_row_digest": self.normalized_row_digest,
            "observed_at": self.observed_at,
            "fields": dict(self.fields),
            "resolver_id": self.resolver_id,
            "resolved_at": self.resolved_at,
        }


def unresolved(reason: str, *, kind: str | None = None, reference: Mapping[str, Any] | None = None, detail: str | None = None) -> dict[str, Any]:
    if reason not in UNRESOLVED_REASONS:
        raise ValueError(f"unknown unresolved reason: {reason}")
    result: dict[str, Any] = {"status": "unresolved", "reason": reason}
    if kind is not None:
        result["kind"] = kind
    if reference is not None:
        result["reference"] = dict(reference)
    if detail is not None:
        result["detail"] = detail
    return result


class EvidenceResolver(Protocol):
    resolver_id: str

    def resolve_fact(self, *, kind: str, scope: Mapping[str, Any], reference: Mapping[str, Any], now: Any = None) -> dict[str, Any]:
        ...


class UnavailableResolver:
    resolver_id = "resolver:unavailable"

    def resolve_fact(self, *, kind: str, scope: Mapping[str, Any], reference: Mapping[str, Any], now: Any = None) -> dict[str, Any]:
        return unresolved("resolver_unavailable", kind=kind, reference=reference)


_DEFAULT_RESOLVER: EvidenceResolver = UnavailableResolver()


def resolve_fact(*, kind: str, scope: Mapping[str, Any], reference: Mapping[str, Any], now: Any = None, resolver: EvidenceResolver | None = None) -> dict[str, Any]:
    active = _DEFAULT_RESOLVER if resolver is None else resolver
    try:
        result = active.resolve_fact(kind=kind, scope=scope, reference=reference, now=now)
    except Exception as exc:
        # Fail closed: resolver errors never become a match.
        return unresolved("resolver_unavailable", kind=kind, reference=reference, detail=type(exc).__name__)
    if not isinstance(result, dict) or result.get("status") not in {"resolved", "unresolved"}:
        return unresolved("resolver_unavailable", kind=kind, reference=reference, detail="invalid_resolver_result")
    return result


class PreloadedResolver:
    """Host-controlled synthetic resolver for tests. Not a trust switch."""

    def __init__(self, resolver_id: str = "resolver:preloaded-synthetic"):
        self.resolver_id = resolver_id
        self._facts: list[dict[str, Any]] = []

    def load(self, fact: Mapping[str, Any]) -> None:
        required = (
            "kind", "scope", "subject", "source_authority", "source_id",
            "source_revision", "source_content_digest", "row_locator",
            "normalized_row_digest", "observed_at", "fields",
        )
        missing = [k for k in required if k not in fact]
        if missing:
            raise ValueError(f"preloaded fact missing fields: {missing}")
        self._facts.append(dict(fact))

    def resolve_fact(self, *, kind: str, scope: Mapping[str, Any], reference: Mapping[str, Any], now: Any = None) -> dict[str, Any]:
        source_id = reference.get("source_id")
        source_revision = reference.get("source_revision")
        source_content_digest = reference.get("source_content_digest")
        if not isinstance(source_id, str) or not source_id:
            return unresolved("source_not_found", kind=kind, reference=reference)
        matches = [f for f in self._facts if f["kind"] == kind and f["source_id"] == source_id]
        if not matches:
            return unresolved("source_not_found", kind=kind, reference=reference)
        # Scope must match exactly on declared scope keys.
        scoped = []
        for f in matches:
            fact_scope = f.get("scope", {})
            if all(fact_scope.get(k) == v for k, v in dict(scope).items()):
                scoped.append(f)
        if not scoped:
            return unresolved("scope_mismatch", kind=kind, reference=reference)
        if source_revision is not None:
            scoped = [f for f in scoped if f["source_revision"] == source_revision]
            if not scoped:
                return unresolved("version_drift", kind=kind, reference=reference)
        if len(scoped) != 1:
            return unresolved("source_ambiguous", kind=kind, reference=reference)
        fact = scoped[0]
        if source_content_digest is not None and fact["source_content_digest"] != source_content_digest:
            return unresolved("source_digest_mismatch", kind=kind, reference=reference)
        # Cutoff: observed_at must be <= now when now is provided.
        if now is not None:
            try:
                if _format_time(fact["observed_at"]) > _format_time(now):
                    return unresolved("stale_evidence", kind=kind, reference=reference)
            except Exception:
                return unresolved("cutoff_missing", kind=kind, reference=reference)
        return ResolvedFact(
            kind=fact["kind"],
            scope=dict(fact["scope"]),
            subject=dict(fact["subject"]),
            source_authority=fact["source_authority"],
            source_id=fact["source_id"],
            source_revision=fact["source_revision"],
            source_content_digest=fact["source_content_digest"],
            row_locator=fact["row_locator"],
            normalized_row_digest=fact["normalized_row_digest"],
            observed_at=fact["observed_at"],
            fields=dict(fact["fields"]),
            resolver_id=self.resolver_id,
            resolved_at=_format_time(now) if now is not None else fact["observed_at"],
        ).as_dict()
