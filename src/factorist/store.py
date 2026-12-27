"""Durable command boundary: request store, principals, grants (P01).

One Factorist-owned SQLite store separate from Contextist. Every
command runs in a single transaction that updates the current row,
appends an immutable fact, queues pending external operations, and
records the idempotency outcome — all or nothing.

Identity rules:

- Principals are resolved only from the operator-controlled mapping
  (external authenticated identity -> principal + scoped grant).
  Commands never accept a principal, role, or grant claim inside the
  payload; such fields are rejected.
- Authorization (grant validity, operation, product scope, expiry)
  is rechecked on every command, including idempotent replays.
- Idempotency is bound to (authenticated principal, command ID,
  payload digest): an identical authorized replay returns the
  original outcome with no new mutation; the same command ID with a
  changed payload is rejected.
- Credentials never enter the store; the mapping carries only
  public identifiers and grant scopes.

Denials are appended to a protected audit table without payload
contents (identifiers and codes only). Correlation IDs and reasons
are tracing metadata: they are recorded on facts but are not part
of the payload digest, so an authorized replay may carry a new
correlation ID and still returns the original outcome.
"""

import hashlib
import json
import math
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


class StoreError(Exception):
    code = "store_error"

    def __init__(self, detail="", **fields):
        super().__init__(detail or self.code)
        self.detail = detail or self.code
        self.fields = fields


class UnknownPrincipal(StoreError):
    code = "unknown_principal"


class GrantRevoked(StoreError):
    code = "grant_revoked"


class GrantExpired(StoreError):
    code = "grant_expired"


class Forbidden(StoreError):
    code = "forbidden"


class InvalidPayload(StoreError):
    code = "invalid_payload"


class ChangedPayload(StoreError):
    code = "changed_payload"


class NotFound(StoreError):
    code = "not_found"


class StaleVersion(StoreError):
    code = "stale_version"


class RequestExists(StoreError):
    code = "request_exists"


class SchemaIncompatible(StoreError):
    code = "schema_incompatible"


class ProposalRejected(StoreError):
    code = "proposal_rejected"


class UnsupportedMode(StoreError):
    code = "unsupported_mode"


class AdvisoryMode(StoreError):
    code = "advisory_mode"


class SelfReview(StoreError):
    code = "self_review"


class DependenciesUnmet(StoreError):
    code = "dependencies_unmet"


class PrerequisiteMissing(StoreError):
    code = "prerequisite_missing"


class PlanRejected(StoreError):
    code = "plan_rejected"


class AdmissionDenied(StoreError):
    code = "admission_denied"


class DuplicateRequest(StoreError):
    code = "duplicate_request"


class WrongDigest(StoreError):
    code = "wrong_digest"


class SelectorMismatch(StoreError):
    code = "selector_mismatch"


def parse_time(value):
    """Parse an ISO-8601 timestamp (accepting trailing Z) to aware UTC."""
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_time(value):
    # Fixed microsecond precision keeps lexicographic order equal to
    # chronological order for canonical UTC timestamps.
    return parse_time(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@dataclass(frozen=True)
class ResolvedPrincipal:
    external_id: str
    principal_id: str
    kind: str
    grant_id: str
    operations: frozenset
    products: frozenset
    expires_at: str | None
    revoked: bool
    # Carried for later steps (P04+); recorded now so the mapping
    # schema does not need a breaking change when enforcement lands.
    data_classes: frozenset = frozenset()
    paths: tuple = ()
    spend_limit: str | None = None
    delegator: str | None = None


def load_mapping(path):
    """Load and validate the operator principal mapping (no secrets).

    Rejects duplicate external IDs (identities are never recycled),
    missing required fields, wrongly typed scopes, and unparseable
    expiry timestamps (naive timestamps are read as UTC).
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    entries = data.get("principals")
    if not isinstance(entries, list):
        raise InvalidPayload("mapping must contain a principals list")
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise InvalidPayload("mapping entries must be objects")
        for field in ("external_id", "principal_id", "grant_id"):
            if not (isinstance(entry.get(field), str) and entry[field].strip()):
                raise InvalidPayload(f"mapping entry requires non-empty {field}")
        if entry["external_id"] in seen:
            raise InvalidPayload(f"duplicate external_id {entry['external_id']!r}")
        seen.add(entry["external_id"])
        for field in ("operations", "products", "data_classes", "paths"):
            value = entry.get(field, [])
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise InvalidPayload(f"mapping {field} must be a list of strings")
        if entry.get("expires_at") is not None:
            try:
                parse_time(entry["expires_at"])
            except ValueError as exc:
                raise InvalidPayload(
                    f"mapping expires_at is not a valid timestamp: {entry['expires_at']!r}"
                ) from exc
    return entries


def resolve_principal(mapping, external_id):
    """Resolve an authenticated external identity to a principal.

    This is the only way command actors are produced; identity is
    never taken from command payloads or prompt text.
    """
    for entry in mapping:
        if entry.get("external_id") == external_id:
            return ResolvedPrincipal(
                external_id=entry["external_id"],
                principal_id=entry["principal_id"],
                kind=entry.get("kind", "human"),
                grant_id=entry["grant_id"],
                operations=frozenset(entry.get("operations", [])),
                products=frozenset(entry.get("products", [])),
                expires_at=entry.get("expires_at"),
                revoked=bool(entry.get("revoked", False)),
                data_classes=frozenset(entry.get("data_classes", [])),
                paths=tuple(entry.get("paths", [])),
                spend_limit=entry.get("spend_limit"),
                delegator=entry.get("delegator"),
            )
    raise UnknownPrincipal(f"no principal mapped for external identity {external_id!r}")


def authorize(actor, operation, product_id, now):
    """Check grant validity, operation, and product scope (deny by default)."""
    if actor.revoked:
        raise GrantRevoked(f"grant {actor.grant_id} is revoked", grant_id=actor.grant_id)
    if actor.expires_at is not None and parse_time(actor.expires_at) <= parse_time(now):
        raise GrantExpired(
            f"grant {actor.grant_id} expired at {actor.expires_at}",
            grant_id=actor.grant_id,
        )
    if operation not in actor.operations:
        raise Forbidden(f"grant {actor.grant_id} lacks operation {operation}")
    if product_id is not None and product_id not in actor.products:
        raise Forbidden(f"grant {actor.grant_id} is not scoped to product {product_id!r}")


def _valid_window_key(key):
    """Well-formed settlement window key: 'fixed' or '<start>:<end>' ints."""
    if key == "fixed":
        return True
    if not isinstance(key, str) or key != key.strip():
        return False
    parts = key.split(":")
    if len(parts) != 2:
        return False
    try:
        start, end = int(parts[0]), int(parts[1])
    except ValueError:
        return False
    # Canonical spelling only: no signs, padding, or leading zeros,
    # so a settlement key always matches canonical window queries.
    if [str(start), str(end)] != parts:
        return False
    return 0 <= start < end


ROUTE_BINDING_FIELDS = (
    "resource", "agent", "provider", "model",
    "selector", "profile", "adapter_version",
)


def validate_route_authority(authority):
    """Shared shape validation for stored route authority (RM02).

    Used at plan approval time and re-checked at admission, so a
    malformed stored row fails closed instead of permitting all.
    """
    if not isinstance(authority, dict):
        raise InvalidPayload("route_authority must be an object")
    # P12-RM07-F: only the two protected fields are permitted at the
    # top level. Unvalidated policy surfaces (e.g. a caller-supplied
    # required_observations override) are rejected, never honored.
    unknown_top = sorted(set(authority) - {"approved_account", "permitted_bindings"})
    if unknown_top:
        raise InvalidPayload(
            "route_authority has unknown fields: " + ", ".join(unknown_top)
        )
    account = authority.get("approved_account")
    if not (isinstance(account, str) and account.strip()):
        raise InvalidPayload("route_authority.approved_account is required")
    bindings = authority.get("permitted_bindings")
    if not isinstance(bindings, list) or not bindings:
        raise InvalidPayload("route_authority.permitted_bindings must be a non-empty list")
    for binding in bindings:
        if not isinstance(binding, dict) or not binding:
            raise InvalidPayload("route_authority binding requires at least one constraint")
        unknown = sorted(set(binding) - set(ROUTE_BINDING_FIELDS))
        if unknown:
            raise InvalidPayload(
                "route_authority binding has unknown fields: " + ", ".join(unknown)
            )
        for field, value in binding.items():
            if not (isinstance(value, str) and value.strip()):
                raise InvalidPayload(
                    f"route_authority binding {field} must be a non-empty string"
                )
    return authority


def route_authority_digest(authority):
    """Canonical SHA-256 of a route-authority document (RM02)."""
    canonical = json.dumps(
        authority, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def plan_digest_material(base_digests, allowance_policy_digest, allowance_exempt, route_authority_digest_value=None):
    """Plan-digest document shared by approvals and store amend.

    Legacy revisions (no policy, no exemption) keep the 5-key
    shape; allowance-carrying revisions add the policy digest
    and exemption flag so the plan approval subject binds the
    allowance terms (declared or inherited identically).
    """
    material = dict(base_digests)
    if allowance_policy_digest is not None or allowance_exempt:
        material["allowance_policy_digest"] = allowance_policy_digest
        material["allowance_exempt"] = bool(allowance_exempt)
    if route_authority_digest_value is not None:
        material["route_authority_digest"] = route_authority_digest_value
    canonical = json.dumps(
        material, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def payload_digest(payload, expected_version):
    canonical = json.dumps(
        {"payload": payload, "expected_version": expected_version},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    request_id TEXT PRIMARY KEY,
    product_id TEXT NOT NULL,
    title TEXT NOT NULL,
    state TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS facts (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    actor_kind TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    command_id TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    before_version INTEGER NOT NULL,
    after_version INTEGER NOT NULL,
    reason TEXT,
    entity_id TEXT,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS facts_no_update BEFORE UPDATE ON facts
BEGIN SELECT RAISE(ABORT, 'facts are immutable'); END;
CREATE TRIGGER IF NOT EXISTS facts_no_delete BEFORE DELETE ON facts
BEGIN SELECT RAISE(ABORT, 'facts are immutable'); END;
CREATE TABLE IF NOT EXISTS pending_operations (
    operation_id TEXT PRIMARY KEY,
    operation_type TEXT NOT NULL,
    status TEXT NOT NULL,
    request_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    created_sequence INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    delivered_at TEXT
);
CREATE TABLE IF NOT EXISTS sources (
    source_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    product_id TEXT NOT NULL,
    scope_type TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    locator TEXT NOT NULL,
    digest TEXT NOT NULL,
    authority_class TEXT NOT NULL,
    custodian TEXT NOT NULL,
    selector TEXT,
    effective_from TEXT,
    supersedes_revision INTEGER NOT NULL,
    audience TEXT NOT NULL DEFAULT 'operators',
    registered_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (product_id, source_id, revision)
);
CREATE TRIGGER IF NOT EXISTS sources_no_update BEFORE UPDATE ON sources
BEGIN SELECT RAISE(ABORT, 'sources are immutable per revision'); END;
CREATE TRIGGER IF NOT EXISTS sources_no_delete BEFORE DELETE ON sources
BEGIN SELECT RAISE(ABORT, 'sources are immutable per revision'); END;
CREATE TABLE IF NOT EXISTS context_links (
    request_id TEXT PRIMARY KEY,
    product_id TEXT NOT NULL,
    contextist_work_id TEXT NOT NULL,
    contextist_db_identity TEXT NOT NULL,
    head_revision INTEGER NOT NULL,
    head_generation INTEGER NOT NULL,
    initialized_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS context_links_no_update BEFORE UPDATE ON context_links
BEGIN SELECT RAISE(ABORT, 'context links are immutable'); END;
CREATE TRIGGER IF NOT EXISTS context_links_no_delete BEFORE DELETE ON context_links
BEGIN SELECT RAISE(ABORT, 'context links are immutable'); END;
CREATE TABLE IF NOT EXISTS messages (
    message_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    actor_kind TEXT NOT NULL,
    body TEXT NOT NULL,
    proposal_id TEXT,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS messages_no_update BEFORE UPDATE ON messages
BEGIN SELECT RAISE(ABORT, 'messages are immutable'); END;
CREATE TRIGGER IF NOT EXISTS messages_no_delete BEFORE DELETE ON messages
BEGIN SELECT RAISE(ABORT, 'messages are immutable'); END;
CREATE TABLE IF NOT EXISTS proposals (
    proposal_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    participant_id TEXT NOT NULL,
    state TEXT NOT NULL,
    question TEXT NOT NULL,
    bundle_digest TEXT NOT NULL,
    omissions_json TEXT NOT NULL,
    blockers_json TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    created_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS proposals_no_update BEFORE UPDATE ON proposals
BEGIN SELECT RAISE(ABORT, 'proposals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS proposals_no_delete BEFORE DELETE ON proposals
BEGIN SELECT RAISE(ABORT, 'proposals are immutable'); END;
CREATE TABLE IF NOT EXISTS plans (
    plan_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    mode TEXT NOT NULL,
    requirements_digest TEXT NOT NULL,
    criteria_digest TEXT NOT NULL,
    target_digest TEXT NOT NULL,
    budget_digest TEXT NOT NULL,
    plan_digest TEXT NOT NULL,
    allowance_policy_json TEXT,
    allowance_policy_digest TEXT,
    allowance_exempt INTEGER NOT NULL DEFAULT 0,
    route_authority_json TEXT,
    route_authority_digest TEXT,
    created_by TEXT NOT NULL,
    creator_grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (request_id, revision)
);
CREATE TRIGGER IF NOT EXISTS plans_no_update BEFORE UPDATE ON plans
BEGIN SELECT RAISE(ABORT, 'plans are immutable per revision'); END;
CREATE TRIGGER IF NOT EXISTS plans_no_delete BEFORE DELETE ON plans
BEGIN SELECT RAISE(ABORT, 'plans are immutable per revision'); END;
CREATE TABLE IF NOT EXISTS work_items (
    work_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    title TEXT NOT NULL,
    depends_on_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (plan_id, work_id)
);
CREATE TRIGGER IF NOT EXISTS work_items_no_update BEFORE UPDATE ON work_items
BEGIN SELECT RAISE(ABORT, 'work items are immutable'); END;
CREATE TRIGGER IF NOT EXISTS work_items_no_delete BEFORE DELETE ON work_items
BEGIN SELECT RAISE(ABORT, 'work items are immutable'); END;
CREATE TABLE IF NOT EXISTS grants (
    grant_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    subject_digest TEXT NOT NULL,
    work_id TEXT,
    approved_by TEXT NOT NULL,
    approver_kind TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS grants_no_update BEFORE UPDATE ON grants
BEGIN SELECT RAISE(ABORT, 'grants are immutable'); END;
CREATE TRIGGER IF NOT EXISTS grants_no_delete BEFORE DELETE ON grants
BEGIN SELECT RAISE(ABORT, 'grants are immutable'); END;
CREATE TABLE IF NOT EXISTS evaluations (
    evaluation_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    snapshot_digest TEXT NOT NULL,
    decision_digest TEXT,
    catalog_revision TEXT NOT NULL,
    admission_reason TEXT,
    reason_refs_json TEXT NOT NULL,
    created_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS evaluations_no_update BEFORE UPDATE ON evaluations
BEGIN SELECT RAISE(ABORT, 'evaluations are immutable'); END;
CREATE TRIGGER IF NOT EXISTS evaluations_no_delete BEFORE DELETE ON evaluations
BEGIN SELECT RAISE(ABORT, 'evaluations are immutable'); END;
CREATE TABLE IF NOT EXISTS admissions (
    admission_id TEXT PRIMARY KEY,
    evaluation_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    resource TEXT NOT NULL,
    agent TEXT NOT NULL,
    selector TEXT NOT NULL,
    model TEXT NOT NULL,
    provider TEXT NOT NULL,
    account TEXT NOT NULL,
    profile TEXT NOT NULL,
    launcher_agent TEXT NOT NULL,
    adapter_executable TEXT NOT NULL,
    adapter_version TEXT NOT NULL,
    state TEXT NOT NULL,
    created_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    max_snapshot_age_seconds INTEGER
);
CREATE TRIGGER IF NOT EXISTS admissions_no_update BEFORE UPDATE ON admissions
BEGIN SELECT RAISE(ABORT, 'admissions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS admissions_no_delete BEFORE DELETE ON admissions
BEGIN SELECT RAISE(ABORT, 'admissions are immutable'); END;
CREATE TABLE IF NOT EXISTS allowance_reservations (
    reservation_id TEXT PRIMARY KEY,
    admission_id TEXT NOT NULL UNIQUE,
    operation_id TEXT NOT NULL,
    allowance_key TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    budget_digest TEXT NOT NULL,
    unit TEXT NOT NULL,
    denominator INTEGER,
    windows_json TEXT NOT NULL,
    window_key TEXT NOT NULL,
    max_bound INTEGER NOT NULL,
    state TEXT NOT NULL,
    confirmed_amount INTEGER,
    settled_window_key TEXT,
    overrun INTEGER NOT NULL DEFAULT 0,
    request_bound INTEGER,
    warning_threshold INTEGER,
    hard_limit INTEGER,
    pause_on_threshold INTEGER,
    allowance_warning INTEGER NOT NULL DEFAULT 0,
    external_consumption INTEGER NOT NULL DEFAULT 0,
    external_observed_at INTEGER,
    window_observations_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(allowance_key, operation_id)
);
CREATE TABLE IF NOT EXISTS dispatch_intents (
    intent_id TEXT PRIMARY KEY,
    admission_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    resource TEXT NOT NULL,
    selector TEXT NOT NULL,
    account TEXT NOT NULL,
    state TEXT NOT NULL,
    created_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS dispatch_intents_open_unique
    ON dispatch_intents(plan_id, work_id) WHERE state IN ('prepared', 'held');
CREATE TRIGGER IF NOT EXISTS dispatch_intents_no_delete BEFORE DELETE ON dispatch_intents
BEGIN SELECT RAISE(ABORT, 'dispatch intents are immutable'); END;
CREATE TABLE IF NOT EXISTS slot_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    admission_id TEXT,
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL
);
INSERT OR IGNORE INTO slot_state (id, admission_id, updated_at, updated_by)
    VALUES (1, NULL, '', 'system');
CREATE TABLE IF NOT EXISTS pauses (
    product_id TEXT PRIMARY KEY,
    paused INTEGER NOT NULL,
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    admission_id TEXT NOT NULL,
    intent_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    state TEXT NOT NULL,
    selector TEXT NOT NULL,
    receipt_status TEXT,
    dispatcher_exit INTEGER,
    adapter_exit INTEGER,
    receipt_digest TEXT,
    report_ref TEXT,
    report_digest TEXT,
    identity_evidence TEXT,
    tree_digest_before TEXT NOT NULL,
    tree_digest_after TEXT,
    patch_digest TEXT,
    patch_paths_json TEXT NOT NULL DEFAULT '[]',
    hold_reasons_json TEXT NOT NULL DEFAULT '[]',
    internal_calls INTEGER,
    launch_state TEXT,
    invocation_state TEXT,
    internal_sends INTEGER,
    launched_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    stop_requested_at TEXT,
    containment_state TEXT,
    inspection_json TEXT,
    disposition TEXT,
    reconciled_at TEXT,
    base_commit TEXT,
    allowed_paths_json TEXT NOT NULL DEFAULT '[]'
);
CREATE TRIGGER IF NOT EXISTS attempts_no_delete BEFORE DELETE ON attempts
BEGIN SELECT RAISE(ABORT, 'attempts are retained'); END;
CREATE TABLE IF NOT EXISTS verifications (
    verification_id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    tree_digest TEXT NOT NULL,
    patch_digest TEXT,
    criteria_digest TEXT NOT NULL,
    oracle_version TEXT NOT NULL,
    result TEXT NOT NULL,
    checks_json TEXT NOT NULL,
    verified_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS verifications_no_update BEFORE UPDATE ON verifications
BEGIN SELECT RAISE(ABORT, 'verifications are immutable'); END;
CREATE TRIGGER IF NOT EXISTS verifications_no_delete BEFORE DELETE ON verifications
BEGIN SELECT RAISE(ABORT, 'verifications are immutable'); END;
CREATE TABLE IF NOT EXISTS acceptances (
    acceptance_id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL,
    verification_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    tree_digest TEXT NOT NULL,
    criteria_digest TEXT NOT NULL,
    accepted_by TEXT NOT NULL,
    approver_kind TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS acceptances_no_update BEFORE UPDATE ON acceptances
BEGIN SELECT RAISE(ABORT, 'acceptances are immutable'); END;
CREATE TRIGGER IF NOT EXISTS acceptances_no_delete BEFORE DELETE ON acceptances
BEGIN SELECT RAISE(ABORT, 'acceptances are immutable'); END;
CREATE TABLE IF NOT EXISTS observations (
    observation_id TEXT PRIMARY KEY,
    attempt_id TEXT,
    request_id TEXT NOT NULL,
    plan_id TEXT,
    work_id TEXT,
    product_id TEXT NOT NULL,
    role TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    route_json TEXT NOT NULL,
    started_at TEXT,
    ended_at TEXT,
    elapsed_ms INTEGER,
    queue_ms INTEGER,
    terminal_reason TEXT,
    evidence_source TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    recorded_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS observations_no_update BEFORE UPDATE ON observations
BEGIN SELECT RAISE(ABORT, 'observations are immutable'); END;
CREATE TRIGGER IF NOT EXISTS observations_no_delete BEFORE DELETE ON observations
BEGIN SELECT RAISE(ABORT, 'observations are immutable'); END;
CREATE TABLE IF NOT EXISTS reconciliation_evidence (
    evidence_id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    record_id TEXT NOT NULL,
    digest TEXT,
    account TEXT,
    model TEXT,
    selector TEXT,
    artifact_digest TEXT,
    revision TEXT,
    launch_id TEXT,
    decision_id TEXT,
    admission_id TEXT,
    amount INTEGER,
    currency TEXT,
    unit TEXT,
    usage_scope TEXT,
    window_start INTEGER,
    window_end INTEGER,
    started_at INTEGER,
    ended_at INTEGER,
    reported_at INTEGER,
    status TEXT,
    claimed_attempt_id TEXT,
    source TEXT,
    created_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(kind, record_id)
);
CREATE TRIGGER IF NOT EXISTS reconciliation_evidence_no_update BEFORE UPDATE ON reconciliation_evidence
BEGIN SELECT RAISE(ABORT, 'reconciliation evidence is immutable'); END;
CREATE TRIGGER IF NOT EXISTS reconciliation_evidence_no_delete BEFORE DELETE ON reconciliation_evidence
BEGIN SELECT RAISE(ABORT, 'reconciliation evidence is immutable'); END;
CREATE TABLE IF NOT EXISTS reconciliation_corrections (
    correction_id TEXT PRIMARY KEY,
    evidence_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    record_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    source TEXT NOT NULL,
    registered_source TEXT,
    registered_source_revision INTEGER,
    registered_source_digest TEXT,
    evidence_source TEXT,
    original_digest TEXT,
    command_id TEXT NOT NULL,
    reason TEXT,
    digest TEXT,
    account TEXT,
    model TEXT,
    selector TEXT,
    artifact_digest TEXT,
    revision TEXT,
    launch_id TEXT,
    decision_id TEXT,
    admission_id TEXT,
    amount INTEGER,
    currency TEXT,
    unit TEXT,
    usage_scope TEXT,
    window_start INTEGER,
    window_end INTEGER,
    started_at INTEGER,
    ended_at INTEGER,
    reported_at INTEGER,
    status TEXT,
    claimed_attempt_id TEXT,
    created_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS reconciliation_corrections_no_update BEFORE UPDATE ON reconciliation_corrections
BEGIN SELECT RAISE(ABORT, 'reconciliation corrections are immutable'); END;
CREATE TRIGGER IF NOT EXISTS reconciliation_corrections_no_delete BEFORE DELETE ON reconciliation_corrections
BEGIN SELECT RAISE(ABORT, 'reconciliation corrections are immutable'); END;
CREATE TABLE IF NOT EXISTS reconciliation_results (
    result_id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL,
    status TEXT NOT NULL,
    reasons_json TEXT NOT NULL,
    created_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS reconciliation_results_no_update BEFORE UPDATE ON reconciliation_results
BEGIN SELECT RAISE(ABORT, 'reconciliation results are immutable'); END;
CREATE TRIGGER IF NOT EXISTS reconciliation_results_no_delete BEFORE DELETE ON reconciliation_results
BEGIN SELECT RAISE(ABORT, 'reconciliation results are immutable'); END;
CREATE TABLE IF NOT EXISTS handoff_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    digest TEXT NOT NULL UNIQUE,
    work_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    content_json TEXT NOT NULL,
    created_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS handoff_snapshots_no_update BEFORE UPDATE ON handoff_snapshots
BEGIN SELECT RAISE(ABORT, 'handoff snapshots are immutable'); END;
CREATE TRIGGER IF NOT EXISTS handoff_snapshots_no_delete BEFORE DELETE ON handoff_snapshots
BEGIN SELECT RAISE(ABORT, 'handoff snapshots are immutable'); END;
CREATE TABLE IF NOT EXISTS handoff_approvals (
    approval_id TEXT PRIMARY KEY,
    snapshot_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    work_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    recipient_principal_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    expected_version INTEGER NOT NULL,
    approver_id TEXT NOT NULL,
    approver_kind TEXT NOT NULL,
    reason TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS handoff_approvals_no_update BEFORE UPDATE ON handoff_approvals
BEGIN SELECT RAISE(ABORT, 'handoff approvals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS handoff_approvals_no_delete BEFORE DELETE ON handoff_approvals
BEGIN SELECT RAISE(ABORT, 'handoff approvals are immutable'); END;
CREATE TABLE IF NOT EXISTS handoff_grants (
    grant_row_id TEXT PRIMARY KEY,
    snapshot_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    work_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    recipient_principal_id TEXT NOT NULL,
    approval_id TEXT NOT NULL,
    issued_by TEXT NOT NULL,
    issuer_kind TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    revoke_reason TEXT,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS handoff_grants_no_delete BEFORE DELETE ON handoff_grants
BEGIN SELECT RAISE(ABORT, 'handoff grants are append-only'); END;
CREATE TRIGGER IF NOT EXISTS handoff_grants_no_update BEFORE UPDATE ON handoff_grants
WHEN OLD.revoked_at IS NOT NULL
  OR NEW.revoked_at IS NULL
  OR NEW.grant_row_id IS NOT OLD.grant_row_id
  OR NEW.snapshot_id IS NOT OLD.snapshot_id
  OR NEW.digest IS NOT OLD.digest
  OR NEW.work_id IS NOT OLD.work_id
  OR NEW.plan_id IS NOT OLD.plan_id
  OR NEW.request_id IS NOT OLD.request_id
  OR NEW.product_id IS NOT OLD.product_id
  OR NEW.recipient_principal_id IS NOT OLD.recipient_principal_id
  OR NEW.approval_id IS NOT OLD.approval_id
  OR NEW.issued_by IS NOT OLD.issued_by
  OR NEW.issuer_kind IS NOT OLD.issuer_kind
  OR NEW.expires_at IS NOT OLD.expires_at
  OR NEW.grant_id IS NOT OLD.grant_id
  OR NEW.created_at IS NOT OLD.created_at
BEGIN SELECT RAISE(ABORT, 'handoff grants may only transition to revoked'); END;
CREATE TABLE IF NOT EXISTS allowance_latches (
    allowance_key TEXT NOT NULL,
    window_key TEXT NOT NULL,
    product_id TEXT,
    latched_at TEXT NOT NULL,
    latched_by TEXT NOT NULL,
    PRIMARY KEY (allowance_key, window_key)
);
CREATE TABLE IF NOT EXISTS idempotencies (
    principal_id TEXT NOT NULL,
    command_id TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    request_id TEXT NOT NULL,
    outcome_version INTEGER NOT NULL,
    outcome_sequence INTEGER NOT NULL,
    PRIMARY KEY (principal_id, command_id)
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    external_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    command_id TEXT NOT NULL,
    code TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is immutable'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT, 'audit is immutable'); END;
CREATE TABLE IF NOT EXISTS resolved_facts (
    fact_id TEXT PRIMARY KEY,
    product_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    subject_json TEXT NOT NULL,
    scope_json TEXT NOT NULL,
    source_authority TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_revision TEXT NOT NULL,
    source_content_digest TEXT NOT NULL,
    row_locator TEXT NOT NULL,
    normalized_row_digest TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    fields_json TEXT NOT NULL,
    resolver_id TEXT NOT NULL,
    resolved_at TEXT NOT NULL,
    captured_by TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    UNIQUE(product_id, kind, source_authority, source_id, source_revision, source_content_digest, row_locator, normalized_row_digest)
);
CREATE TRIGGER IF NOT EXISTS resolved_facts_no_update
BEFORE UPDATE ON resolved_facts
BEGIN SELECT RAISE(ABORT, 'resolved facts are immutable'); END;
CREATE TRIGGER IF NOT EXISTS resolved_facts_no_delete
BEFORE DELETE ON resolved_facts
BEGIN SELECT RAISE(ABORT, 'resolved facts are immutable'); END;
CREATE TABLE IF NOT EXISTS mediation_generations (
    generation_id TEXT PRIMARY KEY,
    trial_ref TEXT NOT NULL UNIQUE,
    approval_ref TEXT NOT NULL UNIQUE,
    product_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    plan_revision_digest TEXT NOT NULL,
    policy_digest TEXT NOT NULL,
    admission_id TEXT NOT NULL UNIQUE,
    reservation_id TEXT NOT NULL,
    allowance_key TEXT NOT NULL,
    window_key TEXT NOT NULL,
    route_digest TEXT NOT NULL,
    state TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    command_id TEXT NOT NULL,
    command_digest TEXT NOT NULL,
    created_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS mediation_generations_no_delete
BEFORE DELETE ON mediation_generations
BEGIN SELECT RAISE(ABORT, 'mediation generations are immutable history'); END;
CREATE TABLE IF NOT EXISTS mediation_requests (
    generation_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    allocated_seq INTEGER NOT NULL,
    state TEXT NOT NULL,
    command_id TEXT NOT NULL,
    command_digest TEXT NOT NULL,
    created_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (generation_id, request_id),
    UNIQUE (generation_id, allocated_seq)
);
CREATE TRIGGER IF NOT EXISTS mediation_requests_no_delete
BEFORE DELETE ON mediation_requests
BEGIN SELECT RAISE(ABORT, 'mediation requests are immutable history'); END;
CREATE UNIQUE INDEX IF NOT EXISTS mediation_one_active_request
    ON mediation_requests (generation_id) WHERE state = 'active';
CREATE TABLE IF NOT EXISTS mediation_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    generation_id TEXT NOT NULL,
    request_id TEXT,
    seq INTEGER NOT NULL,
    event_kind TEXT NOT NULL,
    reason_code TEXT,
    payload_digest TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    command_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (generation_id, seq)
);
CREATE TRIGGER IF NOT EXISTS mediation_events_no_update
BEFORE UPDATE ON mediation_events
BEGIN SELECT RAISE(ABORT, 'mediation events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS mediation_events_no_delete
BEFORE DELETE ON mediation_events
BEGIN SELECT RAISE(ABORT, 'mediation events are append-only'); END;
CREATE TABLE IF NOT EXISTS mediation_arrivals (
    arrival_id TEXT PRIMARY KEY,
    generation_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    arrival_ref TEXT NOT NULL DEFAULT '',
    endpoint_id TEXT NOT NULL,
    endpoint_digest TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    command_id TEXT NOT NULL,
    created_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (generation_id, request_id)
);
CREATE TRIGGER IF NOT EXISTS mediation_arrivals_no_update
BEFORE UPDATE ON mediation_arrivals
BEGIN SELECT RAISE(ABORT, 'mediation arrivals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS mediation_arrivals_no_delete
BEFORE DELETE ON mediation_arrivals
BEGIN SELECT RAISE(ABORT, 'mediation arrivals are immutable'); END;
CREATE TABLE IF NOT EXISTS mediation_billing_facts (
    billing_id TEXT PRIMARY KEY,
    generation_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    amount INTEGER NOT NULL,
    currency TEXT NOT NULL,
    source_digest TEXT NOT NULL,
    corrects_billing_id TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    effective INTEGER NOT NULL DEFAULT 1,
    consumed INTEGER NOT NULL DEFAULT 0,
    observed_at TEXT NOT NULL,
    command_id TEXT NOT NULL,
    created_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS mediation_billing_no_delete
BEFORE DELETE ON mediation_billing_facts
BEGIN SELECT RAISE(ABORT, 'mediation billing facts are retained'); END;
CREATE TABLE IF NOT EXISTS mediation_settlements (
    settlement_id TEXT PRIMARY KEY,
    generation_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    billing_id TEXT NOT NULL,
    amount INTEGER NOT NULL,
    command_id TEXT NOT NULL,
    created_by TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (generation_id, request_id)
);
CREATE TRIGGER IF NOT EXISTS mediation_settlements_no_update
BEFORE UPDATE ON mediation_settlements
BEGIN SELECT RAISE(ABORT, 'mediation settlements are immutable'); END;
CREATE TRIGGER IF NOT EXISTS mediation_settlements_no_delete
BEFORE DELETE ON mediation_settlements
BEGIN SELECT RAISE(ABORT, 'mediation settlements are immutable'); END;
"""

PAYLOAD_FIELDS = {"request_id", "product_id", "title"}
IDENTITY_CLAIM_FIELDS = {"principal", "principal_id", "actor", "role", "grant_id"}


def attempt_no_start(row):
    """One conservative no-start predicate (P12-AC02).

    Returns True only when durable evidence proves no launch,
    no adapter invocation, and no internal send. Unknown or
    conflicting evidence is NOT no-start (retains exposure).
    """
    def _get(name):
        try:
            return row[name]
        except Exception:
            return None
    launch = _get("launch_state")
    invocation = _get("invocation_state")
    sends = _get("internal_sends")
    # New explicit evidence.
    if launch == "none" and invocation == "none" and sends == 0:
        return True
    # Conservative: unknown/conflicting/confirmed is not no-start.
    return False


def attempt_has_activity_evidence(row):
    """True when any durable evidence indicates launch/invocation/send."""
    def _get(name):
        try:
            return row[name]
        except Exception:
            return None
    launch = _get("launch_state")
    invocation = _get("invocation_state")
    sends = _get("internal_sends")
    if launch in ("intent", "confirmed"):
        return True
    if invocation in ("intent", "confirmed"):
        return True
    if isinstance(sends, int) and not isinstance(sends, bool) and sends > 0:
        return True
    ic = _get("internal_calls")
    if isinstance(ic, int) and not isinstance(ic, bool) and ic > 0:
        return True
    return False


class RequestStore:
    """SQLite-backed command boundary (see module docstring)."""

    def __init__(self, path, fault_hook=None, evidence_resolver=None):
        self.path = str(path)
        self._fault_hook = fault_hook or (lambda point: None)
        if evidence_resolver is None:
            from .evidence_resolver import UnavailableResolver
            evidence_resolver = UnavailableResolver()
        self._evidence_resolver = evidence_resolver
        self._conn = sqlite3.connect(self.path, isolation_level=None, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        existing_version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if existing_version > 24:
            raise SchemaIncompatible(
                f"store schema version {existing_version} is newer than supported version 24"
            )
        self._init_schema()
        self._migrate_pending_operations()
        self._migrate_proposals_columns()
        self._migrate_facts_entity()
        self._migrate_plans_creator_column()
        self._migrate_plans_allowance_columns()
        self._migrate_allowance_latches_columns()
        self._migrate_allowance_latch_bindings_table()
        self._migrate_plans_route_columns()
        self._migrate_attempts_columns()
        self._migrate_attempts_internal_calls()
        self._migrate_attempts_launch_evidence()
        self._migrate_admissions_columns()
        self._migrate_allowance_reservations_columns()
        self._migrate_reconciliation_evidence_columns()
        self._migrate_reconciliation_correction_columns()
        self._migrate_resolved_facts_columns()
        self._migrate_mediation_arrival_ref()
        self._check_schema_columns()
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version < 24:
            self._conn.execute("PRAGMA user_version=24")



    def _migrate_attempts_internal_calls(self):
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(attempts)")
        }
        if columns and "internal_calls" not in columns:
            try:
                self._conn.execute(
                    "ALTER TABLE attempts ADD COLUMN internal_calls INTEGER"
                )
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
    def _migrate_attempts_columns(self):
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(attempts)")
        }
        if not columns:
            return
        for column, ddl in (
            ("stop_requested_at", "TEXT"),
            ("containment_state", "TEXT"),
            ("inspection_json", "TEXT"),
            ("disposition", "TEXT"),
            ("reconciled_at", "TEXT"),
            ("base_commit", "TEXT"),
            ("allowed_paths_json", "TEXT NOT NULL DEFAULT '[]'"),
        ):
            if column not in columns:
                try:
                    self._conn.execute(
                        f"ALTER TABLE attempts ADD COLUMN {column} {ddl}"
                    )
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise
    def _migrate_attempts_launch_evidence(self):
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(attempts)")
        }
        if not columns:
            return
        changed = False
        for name, ddl in (
            ("launch_state", "ALTER TABLE attempts ADD COLUMN launch_state TEXT"),
            ("invocation_state", "ALTER TABLE attempts ADD COLUMN invocation_state TEXT"),
            ("internal_sends", "ALTER TABLE attempts ADD COLUMN internal_sends INTEGER"),
        ):
            if name not in columns:
                try:
                    self._conn.execute(ddl)
                    changed = True
                except sqlite3.OperationalError:
                    pass
        if changed:
            # Conservative backfill (P12-AC02): legacy rows only.
            # internal_calls > 0  => sender marker proves invocation was attempted
            # (pre-send marker); intent is the truthful conservative state.
            # internal_calls == 0 => explicit no-send marker recorded by old code.
            # internal_calls NULL => unknown (preserve uncertainty; no derived zero).
            # internal_sends is NULL when unknown (never derived from invocation counter).
            try:
                self._conn.execute(
                    """
                    UPDATE attempts
                    SET launch_state = CASE
                            WHEN internal_calls > 0 THEN 'intent'
                            WHEN internal_calls = 0 THEN 'none'
                            ELSE 'unknown'
                        END,
                        invocation_state = CASE
                            WHEN internal_calls > 0 THEN 'intent'
                            WHEN internal_calls = 0 THEN 'none'
                            ELSE 'unknown'
                        END,
                        internal_sends = CASE
                            WHEN internal_calls IS NULL THEN NULL
                            WHEN internal_calls = 0 THEN 0
                            ELSE NULL
                        END
                    WHERE launch_state IS NULL AND invocation_state IS NULL AND internal_sends IS NULL
                    """
                )
                self._conn.commit()
            except sqlite3.OperationalError:
                pass

    def _migrate_admissions_columns(self):
        # v12 (P12-N): persist the admitted snapshot-age bound so
        # execution can revalidate against the admission-time
        # policy instead of a caller-supplied CLI flag. Pre-v12
        # admissions keep NULL (no bound was recorded).
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(admissions)")
        }
        if columns and "max_snapshot_age_seconds" not in columns:
            try:
                self._conn.execute(
                    "ALTER TABLE admissions ADD COLUMN max_snapshot_age_seconds INTEGER"
                )
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
        # allowance_reservations arrived with v13 in this same
        # change; the CREATE TABLE in _init_schema covers it.
        # (overrun is part of the initial v13 CREATE.)

    def _migrate_allowance_reservations_columns(self):
        # Databases created by pre-release v13 drafts (before the
        # overrun column was added during P12-O review) gain it
        # here; v14 (P12-P) adds threshold/fan-out columns the
        # same additive way. Existing rows keep NULL thresholds.
        columns = {
            row[1]
            for row in self._conn.execute("PRAGMA table_info(allowance_reservations)")
        }
        if not columns:
            return
        for column, ddl in (
            ("overrun", "INTEGER NOT NULL DEFAULT 0"),
            ("request_bound", "INTEGER"),
            ("warning_threshold", "INTEGER"),
            ("hard_limit", "INTEGER"),
            ("pause_on_threshold", "INTEGER"),
            ("allowance_warning", "INTEGER NOT NULL DEFAULT 0"),
            ("external_consumption", "INTEGER NOT NULL DEFAULT 0"),
            ("external_observed_at", "INTEGER"),
            ("window_observations_json", "TEXT"),
        ):
            if column not in columns:
                try:
                    self._conn.execute(
                        f"ALTER TABLE allowance_reservations ADD COLUMN {column} {ddl}"
                    )
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise

    def _migrate_allowance_latches_columns(self):
        columns = {
            row[1]
            for row in self._conn.execute("PRAGMA table_info(allowance_latches)")
        }
        if not columns:
            return
        if "product_id" not in columns:
            try:
                self._conn.execute(
                    "ALTER TABLE allowance_latches ADD COLUMN product_id TEXT"
                )
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise

    def _migrate_allowance_latch_bindings_table(self):
        self._ensure_latch_bindings_table()

    def _migrate_reconciliation_evidence_columns(self):
        columns = {
            row[1]
            for row in self._conn.execute("PRAGMA table_info(reconciliation_evidence)")
        }
        for column, ddl in (("unit", "TEXT"), ("claimed_attempt_id", "TEXT"), ("source", "TEXT")):
            if columns and column not in columns:
                try:
                    self._conn.execute(
                        f"ALTER TABLE reconciliation_evidence ADD COLUMN {column} {ddl}"
                    )
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise

    def _migrate_resolved_facts_columns(self):
        # v21: resolved_facts table (P12-TB02). Table is created in
        # _init_schema; this migration exists for forward-compat pattern.
        return

    def _migrate_reconciliation_correction_columns(self):
        columns = {
            row[1]
            for row in self._conn.execute("PRAGMA table_info(reconciliation_corrections)")
        }
        additions = (
            ("registered_source", "TEXT"),
            ("registered_source_revision", "INTEGER"),
            ("registered_source_digest", "TEXT"),
            ("evidence_source", "TEXT"),
            ("original_digest", "TEXT"),
        )
        for column, ddl in additions:
            if columns and column not in columns:
                try:
                    self._conn.execute(
                        f"ALTER TABLE reconciliation_corrections ADD COLUMN {column} {ddl}"
                    )
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise

    @staticmethod
    def _evidence_original_digest(row):
        """Canonical digest of one immutable evidence row (P12-AC09).

        Binds a correction to the exact original record content:
        attempt/kind/record identity plus every evidence int/str
        field, JSON-canonicalized with sorted keys.
        """
        data = dict(row)
        material = {
            "attempt_id": data.get("attempt_id"),
            "kind": data.get("kind"),
            "record_id": data.get("record_id"),
        }
        for field in RequestStore._EVIDENCE_INT_FIELDS + RequestStore._EVIDENCE_STR_FIELDS:
            material[field] = data.get(field)
        canonical = json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _correction_proof_valid(self, corr, attempt_row):
        """Re-verify one correction's registered-source proof (AC09)."""
        source_id = corr.get("registered_source")
        revision = corr.get("registered_source_revision")
        digest = corr.get("registered_source_digest")
        if not source_id or isinstance(revision, bool) or not isinstance(revision, int) or revision < 1 or not digest:
            return False
        src = self._conn.execute(
            "SELECT * FROM sources WHERE product_id = ? AND source_id = ? AND revision = ?",
            (attempt_row["product_id"], source_id, revision),
        ).fetchone()
        if src is None or src["digest"] != digest or src["authority_class"] != "observation":
            return False
        if src["scope_type"] == "product":
            if src["scope_id"] != attempt_row["product_id"]:
                return False
        elif src["scope_type"] == "work":
            if src["scope_id"] != attempt_row["request_id"]:
                return False
        else:
            return False
        # Re-bind to the immutable original row at evaluation.
        original = self._conn.execute(
            "SELECT * FROM reconciliation_evidence WHERE evidence_id = ?",
            (corr.get("evidence_id"),),
        ).fetchone()
        if original is None:
            return False
        return corr.get("original_digest") == self._evidence_original_digest(original)

    def _migrate_plans_route_columns(self):
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(plans)")
        }
        if not columns:
            return
        for column, ddl in (
            ("route_authority_json", "TEXT"),
            ("route_authority_digest", "TEXT"),
        ):
            if column not in columns:
                try:
                    self._conn.execute(
                        f"ALTER TABLE plans ADD COLUMN {column} {ddl}"
                    )
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise

    def _migrate_plans_allowance_columns(self):
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(plans)")
        }
        if not columns:
            return
        for column, ddl in (
            ("allowance_policy_json", "TEXT"),
            ("allowance_policy_digest", "TEXT"),
            ("allowance_exempt", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in columns:
                try:
                    self._conn.execute(
                        f"ALTER TABLE plans ADD COLUMN {column} {ddl}"
                    )
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise

    def _migrate_plans_creator_column(self):
        # Early P04 drafts named the creator's mapping grant `grant_id`.
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(plans)")
        }
        if columns and "grant_id" in columns and "creator_grant_id" not in columns:
            self._conn.execute(
                "ALTER TABLE plans RENAME COLUMN grant_id TO creator_grant_id"
            )

    def _migrate_facts_entity(self):
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(facts)")
        }
        if columns and "entity_id" not in columns:
            try:
                self._conn.execute("ALTER TABLE facts ADD COLUMN entity_id TEXT")
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise

    def _migrate_proposals_columns(self):
        # Early v3 drafts lacked question/omissions/blockers columns.
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(proposals)")
        }
        if not columns:
            return
        for column in ("question", "omissions_json", "blockers_json"):
            if column not in columns:
                try:
                    self._conn.execute(
                        f"ALTER TABLE proposals ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                    )
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise

    def _migrate_pending_operations(self):
        # v1 stores lack delivered_at on pending_operations.
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(pending_operations)")
        }
        if columns and "delivered_at" not in columns:
            try:
                self._conn.execute(
                    "ALTER TABLE pending_operations ADD COLUMN delivered_at TEXT"
                )
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise

    def _init_schema(self):
        # Two processes opening a brand-new database concurrently can
        # race WAL/schema setup; retry briefly on lock contention,
        # bounded by a total deadline.
        delay = 0.02
        deadline = time.monotonic() + 30.0
        for attempt in range(20):
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=FULL")
                self._conn.execute("PRAGMA foreign_keys=ON")
                self._conn.executescript(SCHEMA)
                return
            except sqlite3.OperationalError as exc:
                if (
                    "locked" not in str(exc).lower()
                    or attempt == 19
                    or time.monotonic() > deadline
                ):
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 0.5)

    def _migrate_mediation_arrival_ref(self):
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(mediation_arrivals)")
        }
        if columns and "arrival_ref" not in columns:
            try:
                self._conn.execute(
                    "ALTER TABLE mediation_arrivals ADD COLUMN arrival_ref TEXT NOT NULL DEFAULT ''"
                )
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise

    def _check_schema_columns(self):
        expected = {
            "requests": {
                "request_id", "product_id", "title", "state", "version",
                "created_at", "updated_at",
            },
            "facts": {
                "sequence", "request_id", "kind", "actor_id", "actor_kind",
                "grant_id", "command_id", "correlation_id", "payload_digest",
                "before_version", "after_version", "reason", "created_at", "entity_id",
            },
            "pending_operations": {
                "operation_id", "operation_type", "status", "request_id",
                "product_id", "created_sequence", "created_at", "delivered_at",
            },
            "sources": {
                "source_id", "revision", "product_id", "scope_type", "scope_id",
                "locator", "digest", "authority_class", "custodian", "selector",
                "effective_from", "supersedes_revision", "audience",
                "registered_by", "grant_id", "created_at",
            },
            "context_links": {
                "request_id", "product_id", "contextist_work_id",
                "contextist_db_identity", "head_revision", "head_generation",
                "initialized_by", "grant_id", "created_at",
            },
            "messages": {
                "message_id", "request_id", "product_id", "actor_id",
                "actor_kind", "body", "proposal_id", "created_at",
            },
            "proposals": {
                "proposal_id", "request_id", "product_id", "participant_id",
                "state", "question", "bundle_digest", "omissions_json",
                "blockers_json", "payload_json", "evidence_json",
                "created_by", "grant_id", "created_at",
            },
            "plans": {
                "plan_id", "request_id", "product_id", "revision", "mode",
                "requirements_digest", "criteria_digest", "target_digest",
                "budget_digest", "plan_digest", "created_by", "creator_grant_id",
                "allowance_policy_json", "allowance_policy_digest",
                "allowance_exempt", "route_authority_json",
                "route_authority_digest", "created_at",
            },
            "work_items": {
                "work_id", "plan_id", "request_id", "product_id", "title",
                "depends_on_json", "created_at",
            },
            "grants": {
                "grant_id", "plan_id", "request_id", "product_id", "kind",
                "subject_digest", "work_id", "approved_by", "approver_kind",
                "created_at",
            },
            "evaluations": {
                "evaluation_id", "request_id", "plan_id", "work_id", "product_id",
                "outcome", "snapshot_digest", "decision_digest",
                "catalog_revision", "admission_reason", "reason_refs_json",
                "created_by", "grant_id", "created_at",
            },
            "admissions": {
                "admission_id", "evaluation_id", "request_id", "plan_id",
                "work_id", "product_id", "resource", "agent", "selector",
                "model", "provider", "account", "profile", "launcher_agent",
                "adapter_executable", "adapter_version", "state",
                "created_by", "grant_id", "created_at",
                "max_snapshot_age_seconds",
            },
            "dispatch_intents": {
                "intent_id", "admission_id", "request_id", "plan_id", "work_id",
                "product_id", "resource", "selector", "account", "state",
                "created_by", "grant_id", "created_at",
            },
            "allowance_reservations": {
                "reservation_id", "admission_id", "operation_id",
                "allowance_key", "actor_id", "grant_id", "budget_digest",
                "unit", "denominator", "windows_json", "window_key", "external_consumption", "external_observed_at",
                "window_observations_json",
                "max_bound", "state", "confirmed_amount",
                "settled_window_key", "overrun", "request_bound",
                "warning_threshold", "hard_limit", "pause_on_threshold",
                "allowance_warning",
                "created_at", "updated_at",
            },
            "slot_state": {"id", "admission_id", "updated_at", "updated_by"},
            "pauses": {"product_id", "paused", "updated_by", "updated_at"},
            "allowance_latches": {"allowance_key", "window_key", "product_id", "latched_at", "latched_by"},
            "attempts": {
                "attempt_id", "admission_id", "intent_id", "request_id",
                "plan_id", "work_id", "product_id", "state", "selector",
                "receipt_status", "dispatcher_exit", "adapter_exit",
                "receipt_digest", "report_ref", "report_digest",
                "identity_evidence", "tree_digest_before", "tree_digest_after",
                "patch_digest", "patch_paths_json", "hold_reasons_json",
                "launched_by", "grant_id", "created_at", "finished_at",
                "stop_requested_at", "containment_state", "inspection_json",
                "disposition", "reconciled_at", "base_commit", "allowed_paths_json",
                "internal_calls", "launch_state", "invocation_state", "internal_sends",
            },
            "verifications": {
                "verification_id", "attempt_id", "request_id", "plan_id",
                "work_id", "product_id", "tree_digest", "patch_digest",
                "criteria_digest", "oracle_version", "result", "checks_json",
                "verified_by", "grant_id", "created_at",
            },
            "acceptances": {
                "acceptance_id", "attempt_id", "verification_id", "request_id",
                "plan_id", "work_id", "product_id", "tree_digest",
                "criteria_digest", "accepted_by", "approver_kind", "grant_id",
                "created_at",
            },
            "observations": {
                "observation_id", "attempt_id", "request_id", "plan_id",
                "work_id", "product_id", "role", "actor_id", "route_json",
                "started_at", "ended_at", "elapsed_ms", "queue_ms",
                "terminal_reason", "evidence_source", "metrics_json",
                "recorded_by", "grant_id", "created_at",
            },
            "reconciliation_evidence": {
                "evidence_id", "attempt_id", "kind", "record_id", "digest",
                "account", "model", "selector", "artifact_digest", "revision",
                "launch_id", "decision_id", "admission_id", "amount", "currency",
                "unit", "usage_scope", "window_start", "window_end", "started_at",
                "ended_at", "reported_at", "status", "claimed_attempt_id", "source", "created_by", "grant_id",
                "created_at",
            },
            "reconciliation_corrections": {
                "correction_id", "evidence_id", "attempt_id", "kind", "record_id",
                "version", "source", "registered_source", "registered_source_revision",
                "registered_source_digest", "evidence_source", "original_digest",
                "command_id", "reason", "digest", "account", "model",
                "selector", "artifact_digest", "revision", "launch_id",
                "decision_id", "admission_id", "amount", "currency", "unit",
                "usage_scope", "window_start", "window_end", "started_at",
                "ended_at", "reported_at", "status", "claimed_attempt_id",
                "created_by", "grant_id", "created_at",
            },
            "reconciliation_results": {
                "result_id", "attempt_id", "status", "reasons_json",
                "created_by", "grant_id", "created_at",
            },
            "handoff_snapshots": {
                "snapshot_id", "digest", "work_id", "plan_id", "request_id",
                "product_id", "content_json", "created_by", "grant_id",
                "created_at",
            },
            "handoff_approvals": {
                "approval_id", "snapshot_id", "digest", "work_id", "plan_id",
                "request_id", "product_id", "recipient_principal_id",
                "decision", "expected_version", "approver_id",
                "approver_kind", "reason", "grant_id", "created_at",
            },
            "handoff_grants": {
                "grant_row_id", "snapshot_id", "digest", "work_id", "plan_id",
                "request_id", "product_id", "recipient_principal_id",
                "approval_id", "issued_by", "issuer_kind", "expires_at",
                "revoked_at", "revoke_reason", "grant_id", "created_at",
            },
            "resolved_facts": {
                "fact_id", "product_id", "kind", "subject_json", "scope_json",
                "source_authority", "source_id", "source_revision",
                "source_content_digest", "row_locator", "normalized_row_digest",
                "observed_at", "fields_json", "resolver_id", "resolved_at",
                "captured_by", "captured_at",
            },
            "idempotencies": {
                "principal_id", "command_id", "payload_digest", "request_id",
                "outcome_version", "outcome_sequence",
            },
            "audit": {
                "id", "created_at", "external_id", "principal_id",
                "command_id", "code",
            },
            "mediation_generations": {
                "generation_id", "trial_ref", "approval_ref", "product_id",
                "principal_id", "plan_id", "plan_revision_digest",
                "policy_digest", "admission_id", "reservation_id",
                "allowance_key", "window_key", "route_digest", "state",
                "expires_at", "command_id", "command_digest", "created_by",
                "grant_id", "created_at", "updated_at",
            },
            "mediation_requests": {
                "generation_id", "request_id", "allocated_seq", "state",
                "command_id", "command_digest", "created_by", "grant_id",
                "created_at", "updated_at",
            },
            "mediation_events": {
                "event_id", "generation_id", "request_id", "seq",
                "event_kind", "reason_code", "payload_digest", "actor_id",
                "grant_id", "command_id", "created_at",
            },
            "mediation_arrivals": {
                "arrival_id", "generation_id", "request_id", "arrival_ref",
                "endpoint_id",
                "endpoint_digest", "observed_at", "command_id", "created_by",
                "grant_id", "created_at",
            },
            "mediation_billing_facts": {
                "billing_id", "generation_id", "request_id", "amount",
                "currency", "source_digest", "corrects_billing_id", "version",
                "effective", "consumed", "observed_at", "command_id",
                "created_by", "grant_id", "created_at",
            },
            "mediation_settlements": {
                "settlement_id", "generation_id", "request_id", "billing_id",
                "amount", "command_id", "created_by", "grant_id", "created_at",
            },
        }
        for table, columns in expected.items():
            actual = {
                row[1] for row in self._conn.execute(f"PRAGMA table_info({table})")
            }
            missing = columns - actual
            if missing:
                raise SchemaIncompatible(
                    f"store schema in {table} is missing columns {sorted(missing)}; "
                    "refusing to open an incompatible database"
                )

    # -- MD02 mediation ledger (persist identities/events; no dispatch) --

    @staticmethod
    def _mediation_validate_digest(value, field):
        import re as _re

        if not (isinstance(value, str) and _re.fullmatch(r"[0-9a-f]{64}", value)):
            raise InvalidPayload(f"{field} must be a 64-char lowercase hex digest")

    @staticmethod
    def _mediation_require_str(payload, field, maximum=200):
        value = payload.get(field)
        if not (isinstance(value, str) and value.strip()) or len(value) > maximum:
            raise InvalidPayload(f"{field} must be a non-empty string of at most {maximum} chars")
        return value

    def _mediation_append_event(self, conn, generation_id, request_id, kind,
                                reason_code, digest, actor, command_id, now_s):
        seq = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM mediation_events WHERE generation_id = ?",
            (generation_id,),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO mediation_events (generation_id, request_id, seq, event_kind,"
            " reason_code, payload_digest, actor_id, grant_id, command_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (generation_id, request_id, seq, kind, reason_code, digest,
             actor.principal_id, actor.grant_id, command_id, now_s),
        )
        return seq

    def _mediation_deny_in_tx(self, conn, actor, command_id, now, error):
        conn.execute("ROLLBACK")
        return self._deny(actor, command_id, now, error)

    def open_mediation_generation(self, actor, command_id, payload, now):
        """Open one trial generation bound to an existing admission/reservation.

        Identity/digest persistence only; enabling dispatch is out of
        scope for MD02. Identical replays return the stored outcome;
        conflicting command reuse raises ChangedPayload. Cross-scope
        or stale bindings fail closed with no generation row written.
        """
        try:
            if not (isinstance(command_id, str) and command_id.strip()) or len(command_id) > 200:
                raise InvalidPayload("command_id must be a non-empty string of at most 200 chars")
            if not isinstance(payload, dict):
                raise InvalidPayload("payload must be an object")
            required = {
                "generation_id", "trial_ref", "approval_ref", "product_id",
                "plan_revision_digest", "policy_digest", "admission_id",
                "reservation_id", "allowance_key", "window_key",
                "route_digest", "expires_at",
            }
            unknown = set(payload) - required
            if unknown:
                raise InvalidPayload(f"unknown payload fields: {sorted(unknown)}")
            for field in required:
                self._mediation_require_str(payload, field)
            for field in ("plan_revision_digest", "policy_digest", "route_digest"):
                self._mediation_validate_digest(payload[field], field)
            parse_time(payload["expires_at"])
            authorize(actor, "open_mediation_generation", payload["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = conn.execute(
                "SELECT payload_digest FROM idempotencies"
                " WHERE principal_id = ? AND command_id = ?",
                (actor.principal_id, command_id),
            ).fetchone()
            if seen is not None:
                if seen["payload_digest"] != digest:
                    raise self._mediation_deny_in_tx(
                        conn, actor, command_id, now,
                        ChangedPayload(f"command {command_id} already used with a changed payload"),
                    )
                row = conn.execute(
                    "SELECT generation_id, trial_ref, state FROM mediation_generations"
                    " WHERE command_id = ? AND created_by = ?",
                    (command_id, actor.principal_id),
                ).fetchone()
                conn.execute("COMMIT")
                return {
                    "generation_id": row["generation_id"], "trial_ref": row["trial_ref"],
                    "state": row["state"], "replayed": True,
                }
            if parse_time(payload["expires_at"]) <= parse_time(now):
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "mediation generation already expired", reason="stale_generation"))
            admission = conn.execute(
                "SELECT * FROM admissions WHERE admission_id = ?", (payload["admission_id"],),
            ).fetchone()
            if admission is None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, NotFound(
                    f"admission {payload['admission_id']} not found"))
            reservation = conn.execute(
                "SELECT * FROM allowance_reservations WHERE reservation_id = ?",
                (payload["reservation_id"],),
            ).fetchone()
            mismatch = (
                reservation is None
                or reservation["admission_id"] != payload["admission_id"]
                or reservation["allowance_key"] != payload["allowance_key"]
                or reservation["window_key"] != payload["window_key"]
                or admission["product_id"] != payload["product_id"]
                or admission["created_by"] != actor.principal_id
                or admission["plan_id"] != payload.get("plan_id", admission["plan_id"])
            )
            if mismatch:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "mediation binding does not match admission/reservation scope",
                    reason="mediation_scope_mismatch"))
            for column, param, reason in (
                ("trial_ref", payload["trial_ref"], "mediation_trial_exists"),
                ("approval_ref", payload["approval_ref"], "mediation_trial_exists"),
                ("admission_id", payload["admission_id"], "mediation_attempt_exists"),
                ("generation_id", payload["generation_id"], "mediation_generation_exists"),
            ):
                if conn.execute(
                    f"SELECT generation_id FROM mediation_generations WHERE {column} = ?",
                    (param,),
                ).fetchone() is not None:
                    raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                        "mediation generation identity already bound", reason=reason))
            conn.execute(
                "INSERT INTO mediation_generations (generation_id, trial_ref, approval_ref,"
                " product_id, principal_id, plan_id, plan_revision_digest, policy_digest,"
                " admission_id, reservation_id, allowance_key, window_key, route_digest,"
                " state, expires_at, command_id, command_digest, created_by, grant_id,"
                " created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?)",
                (payload["generation_id"], payload["trial_ref"], payload["approval_ref"],
                 payload["product_id"], actor.principal_id, admission["plan_id"],
                 payload["plan_revision_digest"], payload["policy_digest"],
                 payload["admission_id"], payload["reservation_id"],
                 payload["allowance_key"], payload["window_key"], payload["route_digest"],
                 format_time(payload["expires_at"]), command_id, digest,
                 actor.principal_id, actor.grant_id, now_s, now_s),
            )
            seq = self._mediation_append_event(
                conn, payload["generation_id"], None, "generation_opened", None,
                digest, actor, command_id, now_s)
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, 1, ?)",
                (actor.principal_id, command_id, digest, payload["generation_id"], seq),
            )
            conn.execute("COMMIT")
            return {
                "generation_id": payload["generation_id"], "trial_ref": payload["trial_ref"],
                "state": "open", "replayed": False, "event_seq": seq,
            }
        except StoreError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def register_mediation_request(self, actor, command_id, payload, now):
        """Register one request identity with the next allocated sequence."""
        try:
            if not (isinstance(command_id, str) and command_id.strip()) or len(command_id) > 200:
                raise InvalidPayload("command_id must be a non-empty string of at most 200 chars")
            if not isinstance(payload, dict):
                raise InvalidPayload("payload must be an object")
            required = {"generation_id", "request_id", "product_id"}
            unknown = set(payload) - required
            if unknown:
                raise InvalidPayload(f"unknown payload fields: {sorted(unknown)}")
            for field in required:
                self._mediation_require_str(payload, field)
            authorize(actor, "register_mediation_request", payload["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = conn.execute(
                "SELECT payload_digest FROM idempotencies"
                " WHERE principal_id = ? AND command_id = ?",
                (actor.principal_id, command_id),
            ).fetchone()
            if seen is not None:
                if seen["payload_digest"] != digest:
                    raise self._mediation_deny_in_tx(
                        conn, actor, command_id, now,
                        ChangedPayload(f"command {command_id} already used with a changed payload"),
                    )
                row = conn.execute(
                    "SELECT generation_id, request_id, allocated_seq, state"
                    " FROM mediation_requests WHERE command_id = ? AND created_by = ?",
                    (command_id, actor.principal_id),
                ).fetchone()
                conn.execute("COMMIT")
                return {
                    "generation_id": row["generation_id"], "request_id": row["request_id"],
                    "allocated_seq": row["allocated_seq"], "state": row["state"],
                    "replayed": True,
                }
            gen = conn.execute(
                "SELECT * FROM mediation_generations WHERE generation_id = ?",
                (payload["generation_id"],),
            ).fetchone()
            if gen is None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, NotFound(
                    f"mediation generation {payload['generation_id']} not found"))
            if gen["product_id"] != payload["product_id"] or gen["principal_id"] != actor.principal_id:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "request scope does not match generation", reason="mediation_scope_mismatch"))
            if gen["state"] != "open" or parse_time(gen["expires_at"]) <= parse_time(now):
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "mediation generation is not open", reason="stale_generation"))
            existing = conn.execute(
                "SELECT request_id FROM mediation_requests"
                " WHERE generation_id = ? AND request_id = ?",
                (payload["generation_id"], payload["request_id"]),
            ).fetchone()
            if existing is not None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, DuplicateRequest(
                    f"request {payload['request_id']} already registered in generation"))
            allocated_seq = conn.execute(
                "SELECT COALESCE(MAX(allocated_seq), 0) + 1 FROM mediation_requests"
                " WHERE generation_id = ?",
                (payload["generation_id"],),
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO mediation_requests (generation_id, request_id, allocated_seq,"
                " state, command_id, command_digest, created_by, grant_id, created_at, updated_at)"
                " VALUES (?, ?, ?, 'registered', ?, ?, ?, ?, ?, ?)",
                (payload["generation_id"], payload["request_id"], allocated_seq,
                 command_id, digest, actor.principal_id, actor.grant_id, now_s, now_s),
            )
            seq = self._mediation_append_event(
                conn, payload["generation_id"], payload["request_id"],
                "request_registered", None, digest, actor, command_id, now_s)
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, 1, ?)",
                (actor.principal_id, command_id, digest, payload["request_id"], seq),
            )
            conn.execute("COMMIT")
            return {
                "generation_id": payload["generation_id"], "request_id": payload["request_id"],
                "allocated_seq": allocated_seq, "state": "registered", "replayed": False,
            }
        except StoreError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def set_mediation_request_active(self, actor, command_id, payload, now, active=True):
        """Bookkeeping activation/deactivation transition table (MD08).

        This MD02 primitive is ledger bookkeeping only: it must never
        mint a send permit or stand in for a send-start. Activation
        is allowed only from the durable ``allocated`` state (or as a
        recorded no-op when already active); activation from
        ``registered`` is refused, and activation from ``allocated``
        is refused as well (a slot is not permission to send).
        Deactivation is a recorded no-op
        only from ``registered``/``allocated``; deactivating an
        active/returned/arrived/ambiguous/billed/released request is
        a refused rewind. Only ``begin_mediation_send`` (MD05) may
        authorize a fresh crossing.
        """
        kind = "request_activated" if active else "request_deactivated"
        target_state = "active" if active else "registered"
        try:
            if not (isinstance(command_id, str) and command_id.strip()) or len(command_id) > 200:
                raise InvalidPayload("command_id must be a non-empty string of at most 200 chars")
            if not isinstance(payload, dict):
                raise InvalidPayload("payload must be an object")
            required = {"generation_id", "request_id", "product_id"}
            unknown = set(payload) - required
            if unknown:
                raise InvalidPayload(f"unknown payload fields: {sorted(unknown)}")
            for field in required:
                self._mediation_require_str(payload, field)
            authorize(actor, "register_mediation_request", payload["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        # The active/deactivate mode is part of the command identity:
        # reusing a command id for the opposite transition is a
        # changed payload, never a replay.
        digest = payload_digest({**payload, "active": active}, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = conn.execute(
                "SELECT payload_digest FROM idempotencies"
                " WHERE principal_id = ? AND command_id = ?",
                (actor.principal_id, command_id),
            ).fetchone()
            if seen is not None:
                if seen["payload_digest"] != digest:
                    raise self._mediation_deny_in_tx(
                        conn, actor, command_id, now,
                        ChangedPayload(f"command {command_id} already used with a changed payload"),
                    )
                # The request row's command_id is its registration
                # command, so an activate/deactivate replay must fetch
                # by the payload identity, not by this command id.
                row = conn.execute(
                    "SELECT generation_id, request_id, allocated_seq, state"
                    " FROM mediation_requests"
                    " WHERE generation_id = ? AND request_id = ? AND created_by = ?",
                    (payload["generation_id"], payload["request_id"], actor.principal_id),
                ).fetchone()
                conn.execute("COMMIT")
                return {
                    "generation_id": row["generation_id"], "request_id": row["request_id"],
                    "allocated_seq": row["allocated_seq"], "state": row["state"],
                    "replayed": True,
                }
            gen = conn.execute(
                "SELECT * FROM mediation_generations WHERE generation_id = ?",
                (payload["generation_id"],),
            ).fetchone()
            req = conn.execute(
                "SELECT * FROM mediation_requests WHERE generation_id = ? AND request_id = ?",
                (payload["generation_id"], payload["request_id"]),
            ).fetchone()
            if gen is None or req is None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, NotFound(
                    "mediation generation/request not found"))
            if gen["product_id"] != payload["product_id"] or gen["principal_id"] != actor.principal_id:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "request scope does not match generation", reason="mediation_scope_mismatch"))
            if active and (gen["state"] != "open" or parse_time(gen["expires_at"]) <= parse_time(now)):
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "mediation generation is not open", reason="stale_generation"))
            # MD08 transition table (see docstring): bookkeeping
            # activation never creates a send permit from a merely
            # registered request, and deactivation never rewinds a
            # request that has started, returned, arrived, or reached
            # a terminal state. Refusals write nothing. A slot is not
            # permission to send: activation from ``allocated`` via
            # bookkeeping alone is also refused — only the protected
            # delivery path (begin_mediation_send) may authorize a
            # fresh crossing.
            current = req["state"]
            if active:
                if current == "registered":
                    raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                        "bookkeeping activation requires a durable slot allocation first",
                        reason="mediation_activation_requires_allocation"))
                if current == "allocated":
                    raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                        "a durable slot is not permission to send; use begin_mediation_send",
                        reason="mediation_activation_not_authorized"))
                if current != "active":
                    raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                        "bookkeeping activation cannot revive a terminal/progressed request",
                        reason="mediation_rewind_refused"))
            elif current not in ("registered", "allocated"):
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "bookkeeping deactivation cannot rewind a progressed request",
                    reason="mediation_rewind_refused"))
            # A fresh command that finds the request already in the
            # target state is still recorded (event + idempotency) as
            # an auditable no-op outcome; it must never return an
            # unrecorded "replayed" success that leaves the command
            # id available for a different later mutation.
            # Activation never changes state in this bookkeeping
            # path (allocated->active is refused above; already-active
            # is a recorded no-op), and deactivation is only ever a
            # recorded no-op. The UPDATE below is therefore unreachable
            # for state changes today and is retained only as a guard
            # that no bookkeeping path can move a request backward.
            if active and req["state"] != target_state:
                try:
                    conn.execute(
                        "UPDATE mediation_requests SET state = ?, updated_at = ?"
                        " WHERE generation_id = ? AND request_id = ?",
                        (target_state, now_s, payload["generation_id"], payload["request_id"]),
                    )
                except Exception:
                    raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                        "another mediation request is already active in this generation",
                        reason="mediation_active_exists"))
            seq = self._mediation_append_event(
                conn, payload["generation_id"], payload["request_id"],
                kind, None, digest, actor, command_id, now_s)
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, 1, ?)",
                (actor.principal_id, command_id, digest, payload["request_id"], seq),
            )
            conn.execute("COMMIT")
            return {
                "generation_id": payload["generation_id"], "request_id": payload["request_id"],
                "allocated_seq": req["allocated_seq"],
                "state": target_state if active else req["state"],
                "replayed": False,
            }
        except StoreError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def allocate_mediation_request(self, actor, command_id, payload, now):
        """Atomically allocate one durable slot for a registered request.

        One write transaction revalidates generation/stop/policy/
        expiry, checks every reserved window balance against the
        tighter cap, and commits allocation (+ the single warning
        event at the warning slot) or nothing. Send-start remains a
        separate marker (MD05); allocation never activates a sender.
        Identical replay returns status only; conflicting command
        reuse stops the trial durably and raises ChangedPayload.
        """
        try:
            if not (isinstance(command_id, str) and command_id.strip()) or len(command_id) > 200:
                raise InvalidPayload("command_id must be a non-empty string of at most 200 chars")
            if not isinstance(payload, dict):
                raise InvalidPayload("payload must be an object")
            required = {"generation_id", "request_id", "product_id"}
            unknown = set(payload) - required
            if unknown:
                raise InvalidPayload(f"unknown payload fields: {sorted(unknown)}")
            for field in required:
                self._mediation_require_str(payload, field)
            authorize(actor, "register_mediation_request", payload["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = conn.execute(
                "SELECT payload_digest FROM idempotencies"
                " WHERE principal_id = ? AND command_id = ?",
                (actor.principal_id, command_id),
            ).fetchone()
            if seen is not None:
                if seen["payload_digest"] != digest:
                    # Atomic conflict stop: still inside this write
                    # transaction, durably stop the caller's own
                    # generation (if it is theirs) before releasing
                    # the lock, so no concurrent allocation can slip
                    # in between detection and stop. Another
                    # principal's generation is never side-effected.
                    target = conn.execute(
                        "SELECT * FROM mediation_generations WHERE generation_id = ?",
                        (payload["generation_id"],),
                    ).fetchone()
                    if (
                        target is not None
                        and target["principal_id"] == actor.principal_id
                        and target["state"] == "open"
                    ):
                        conn.execute(
                            "UPDATE mediation_generations SET state = 'stopped', updated_at = ?"
                            " WHERE generation_id = ?",
                            (now_s, payload["generation_id"]),
                        )
                        self._mediation_append_event(
                            conn, payload["generation_id"], None,
                            "generation_stopped", "conflicting_reuse",
                            payload_digest({"generation_id": payload["generation_id"],
                                            "reason": "conflicting_reuse"}, 0),
                            actor, command_id, now_s)
                        conn.execute("COMMIT")
                    else:
                        conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        ChangedPayload(
                            f"command {command_id} already used with a changed payload"))
                row = conn.execute(
                    "SELECT generation_id, request_id, allocated_seq, state"
                    " FROM mediation_requests"
                    " WHERE generation_id = ? AND request_id = ? AND created_by = ?",
                    (payload["generation_id"], payload["request_id"], actor.principal_id),
                ).fetchone()
                if row is None:
                    raise self._mediation_deny_in_tx(conn, actor, command_id, now, NotFound(
                        "mediation request not found for recorded command"))
                conn.execute("COMMIT")
                return {
                    "generation_id": row["generation_id"], "request_id": row["request_id"],
                    "allocated_seq": row["allocated_seq"], "state": row["state"],
                    "replayed": True,
                }
            gen = conn.execute(
                "SELECT * FROM mediation_generations WHERE generation_id = ?",
                (payload["generation_id"],),
            ).fetchone()
            if gen is None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, NotFound(
                    f"mediation generation {payload['generation_id']} not found"))
            if gen["product_id"] != payload["product_id"] or gen["principal_id"] != actor.principal_id:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "allocation scope does not match generation", reason="mediation_scope_mismatch"))
            if gen["state"] == "stopped":
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "mediation generation is stopped", reason="mediation_generation_stopped"))
            if gen["state"] != "open" or parse_time(gen["expires_at"]) <= parse_time(now):
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "mediation generation is not open", reason="stale_generation"))
            unresolved = self._mediation_unresolved_reason(
                conn, payload["generation_id"], now=now)
            if unresolved is not None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "unresolved mediation exposure blocks allocation", reason=unresolved))
            paused = conn.execute(
                "SELECT paused FROM pauses WHERE product_id = ?", (payload["product_id"],),
            ).fetchone()
            if paused is not None and paused["paused"]:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "product is paused", reason="paused"))
            req = conn.execute(
                "SELECT * FROM mediation_requests"
                " WHERE generation_id = ? AND request_id = ?",
                (payload["generation_id"], payload["request_id"]),
            ).fetchone()
            if req is None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, NotFound(
                    "mediation request not found"))
            if conn.execute(
                "SELECT settlement_id FROM mediation_settlements"
                " WHERE generation_id = ? AND request_id = ?",
                (payload["generation_id"], payload["request_id"])).fetchone() is not None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "request already settled; cannot reallocate",
                    reason="already_settled"))
            if req["state"] != "released" and conn.execute(
                "SELECT seq FROM mediation_events"
                " WHERE generation_id = ? AND request_id = ?"
                " AND event_kind = 'nonstart_released'",
                (payload["generation_id"], payload["request_id"])).fetchone() is not None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "request already released on verified non-start proof",
                    reason="already_released"))
            if req["state"] == "allocated":
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, DuplicateRequest(
                    "mediation request already allocated", reason="duplicate_allocation"))
            if req["state"] != "registered":
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "mediation request is not in registrable state for allocation",
                    reason="mediation_request_not_registered"))
            reservation = conn.execute(
                "SELECT * FROM allowance_reservations WHERE reservation_id = ?",
                (gen["reservation_id"],),
            ).fetchone()
            if reservation is None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "generation reservation missing", reason="mediation_scope_mismatch"))
            if reservation["state"] != "outstanding":
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "generation reservation is not outstanding",
                    reason="reservation_not_outstanding"))
            denominator = reservation["denominator"]
            hard_limit = reservation["hard_limit"]
            caps = [v for v in (denominator, hard_limit) if isinstance(v, int) and not isinstance(v, bool)]
            if not caps:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "no proven request cap for generation reservation", reason="cap_unproven"))
            cap = min(caps)
            warning_slot = reservation["warning_threshold"] or 80
            if not isinstance(warning_slot, int) or isinstance(warning_slot, bool) or warning_slot <= 0:
                warning_slot = 80
            warning_slot = min(warning_slot, cap)
            # Every request that has ever allocated counts toward the
            # trial cap (allocated/active/returned/...), so completing
            # a send can never refresh the trial limit.
            allocated_count = conn.execute(
                "SELECT COUNT(*) FROM mediation_requests"
                " WHERE generation_id = ? AND state != 'registered'",
                (payload["generation_id"],),
            ).fetchone()[0]
            if allocated_count >= cap:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "mediation slot cap exhausted", reason="cap_exhausted"))
            # Every reserved window: external + confirmed + other
            # outstanding (excluding this reservation's own bound,
            # which the allocation count represents) + allocated + 1.
            try:
                window_entries = json.loads(reservation["windows_json"] or "[]")
            except ValueError:
                window_entries = None
            if not isinstance(window_entries, list):
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "reservation window evidence is malformed",
                    reason="missing_window_coverage"))
            window_keys = [
                e["key"] for e in window_entries
                if isinstance(e, dict) and isinstance(e.get("key"), str)
            ]
            if not window_keys:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "reservation window evidence is malformed",
                    reason="missing_window_coverage"))
            for wk in window_keys:
                sums = self._allowance_sums(
                    conn, reservation["allowance_key"], wk,
                    confirmed_after_epoch=reservation["external_observed_at"],
                )
                if sums["retained_unknown"]:
                    raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                        "an allowance reservation has unknown effects",
                        reason="unknown_effects_outstanding"))
                own_bound = int(reservation["max_bound"] or 0) if wk in window_keys else 0
                other_outstanding = max(0, sums["outstanding"] - own_bound)
                projected = (
                    int(reservation["external_consumption"] or 0)
                    + sums["confirmed"] + other_outstanding + allocated_count + 1
                )
                if projected > cap:
                    raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                        "allocation would exceed window capacity",
                        reason="insufficient_capacity"))
            conn.execute(
                "UPDATE mediation_requests SET state = 'allocated', updated_at = ?"
                " WHERE generation_id = ? AND request_id = ?",
                (now_s, payload["generation_id"], payload["request_id"]),
            )
            slot = allocated_count + 1
            seq = self._mediation_append_event(
                conn, payload["generation_id"], payload["request_id"],
                "request_allocated", None, digest, actor, command_id, now_s)
            warning_emitted = False
            if slot == warning_slot:
                self._mediation_append_event(
                    conn, payload["generation_id"], payload["request_id"],
                    "slot_warning_emitted", "warning_threshold",
                    payload_digest({"generation_id": payload["generation_id"],
                                    "slot": slot}, 0),
                    actor, command_id, now_s)
                warning_emitted = True
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, 1, ?)",
                (actor.principal_id, command_id, digest, payload["request_id"], seq),
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
            return {
                "generation_id": payload["generation_id"],
                "request_id": payload["request_id"],
                "allocated_seq": req["allocated_seq"],
                "slot": slot,
                "state": "allocated",
                "warning_emitted": warning_emitted,
                "replayed": False,
            }
        except StoreError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def _mediation_unresolved_reason(self, conn, generation_id, now=None):
        """Derive unresolved exposure from durable events, not labels.

        Exposure: a committed send-start with no sender return (and
        no verified non-start release) — stays unresolved even when
        the request was billed from a confirmed arrival. Delivery:
        a sender return with no independent arrival row — stays
        unresolved even if the mutable state label was rewound.
        A historical ``ambiguous`` label is conservatively treated
        as exposure. Crash ambiguity outranks delivery ambiguity.

        Authorization consumers pass the command ``now`` so the
        resolver cutoff applies (future-observed evidence is stale);
        the pure reader (``now=None``) applies no cutoff.
        """
        rows = conn.execute(
            "SELECT r.request_id AS request_id, r.state AS state,"
            " EXISTS (SELECT 1 FROM mediation_events e"
            " WHERE e.generation_id = r.generation_id AND e.request_id = r.request_id"
            " AND e.event_kind = 'send_started') AS has_start,"
            " EXISTS (SELECT 1 FROM mediation_events e2"
            " WHERE e2.generation_id = r.generation_id AND e2.request_id = r.request_id"
            " AND e2.event_kind = 'sender_returned') AS has_return,"
            " EXISTS (SELECT 1 FROM mediation_arrivals a"
            " WHERE a.generation_id = r.generation_id AND a.request_id = r.request_id)"
            " AS has_arrival"
            " FROM mediation_requests r WHERE r.generation_id = ?",
            (generation_id,),
        ).fetchall()
        released_proven = {
            r[0] for r in conn.execute(
                "SELECT DISTINCT request_id FROM mediation_events"
                " WHERE generation_id = ? AND event_kind = 'nonstart_released'",
                (generation_id,),
            ).fetchall()
        }
        for row in rows:
            # A legitimate verified release (durable nonstart_released
            # event) resolves exposure; a bare mutable 'released'
            # label without that event never does.
            if row["state"] == "released" and row["request_id"] in released_proven:
                continue
            if row["has_start"] and not row["has_return"]:
                return "unresolved_exposure"
            if row["state"] == "ambiguous":
                return "unresolved_exposure"
        for row in rows:
            if row["state"] == "released" and row["request_id"] in released_proven:
                continue
            # MD13 (AST-MD-07): delivery uncertainty resolves only on
            # verified arrival evidence (committed start, ordered
            # arrival_recorded event, point-of-use provenance) --
            # never on an arrival row alone.
            if row["has_return"] and not self._mediation_arrival_evidence_ok(
                    conn, generation_id, row["request_id"], now=now):
                return "unresolved_delivery"
        return None

    def _mediation_arrival_provenance_ok(self, conn, generation_id, request_id, now=None):
        """Boolean point-of-use provenance check for an arrival row.

        Non-raising counterpart of the MD11 record/reconcile checks:
        the row's ``arrival_ref`` must resolve to a synthetic-endpoint
        fact matching generation/request/endpoint/digest and the
        stored ``observed_at``. Missing, unresolved, mismatched or
        unavailable evidence is False (fail closed).
        """
        try:
            from .evidence_resolver import resolve_fact as _resolve_fact

            arrival_row = conn.execute(
                "SELECT * FROM mediation_arrivals"
                " WHERE generation_id = ? AND request_id = ?",
                (generation_id, request_id)).fetchone()
            if arrival_row is None or "arrival_ref" not in arrival_row.keys():
                return False
            if not arrival_row["arrival_ref"]:
                return False
            gen = conn.execute(
                "SELECT * FROM mediation_generations WHERE generation_id = ?",
                (generation_id,),
            ).fetchone()
            if gen is None:
                return False
            admission = conn.execute(
                "SELECT plan_id FROM admissions WHERE admission_id = ?",
                (gen["admission_id"],),
            ).fetchone()
            if admission is None:
                return False
            resolved = _resolve_fact(
                kind="mediation_arrival",
                scope={"product_id": gen["product_id"],
                       "plan_id": admission["plan_id"]},
                reference={"source_id": arrival_row["arrival_ref"]},
                now=now,
                resolver=self._evidence_resolver,
            )
            if resolved.get("status") != "resolved":
                return False
            if resolved.get("source_authority") != "synthetic_endpoint":
                return False
            fields = resolved.get("fields") or {}
            expected = {
                "generation_id": generation_id,
                "request_id": request_id,
                "endpoint_id": arrival_row["endpoint_id"],
                "endpoint_digest": arrival_row["endpoint_digest"],
            }
            if any(fields.get(k) != v for k, v in expected.items()):
                return False
            return format_time(resolved.get("observed_at")) == \
                format_time(arrival_row["observed_at"])
        except Exception:
            return False

    def _mediation_arrival_evidence_ok(self, conn, generation_id, request_id, now=None):
        """Shared arrival-validity rule for exposure resolution (MD13).

        Requires the matching committed start, a correctly ordered
        ``arrival_recorded`` event, and independently verified
        provenance at the point of use. Row-only, out-of-order,
        foreign, stale or unverifiable arrivals never resolve.
        """
        start = conn.execute(
            "SELECT seq FROM mediation_events"
            " WHERE generation_id = ? AND request_id = ? AND event_kind = 'send_started'"
            " ORDER BY seq LIMIT 1",
            (generation_id, request_id),
        ).fetchone()
        if start is None:
            return False
        arr_ev = conn.execute(
            "SELECT seq FROM mediation_events"
            " WHERE generation_id = ? AND request_id = ?"
            " AND event_kind = 'arrival_recorded' ORDER BY seq LIMIT 1",
            (generation_id, request_id),
        ).fetchone()
        if arr_ev is None or arr_ev["seq"] < start["seq"]:
            return False
        return self._mediation_arrival_provenance_ok(
            conn, generation_id, request_id, now=now)

    def _mediation_send_start_ok(self, conn, generation_id, request_id):
        """Authentic committed send-start evidence for (generation, request).

        Requires a durable ``send_started`` event scoped to the same
        generation+request. A mutable active flag, bookkeeping
        activation, sender return, or billing fact cannot substitute.
        When an arrival row exists, its ``arrival_recorded`` event
        must also exist and follow the start in sequence (historical
        row-only or out-of-order arrivals are refused, preserved).
        Provenance itself is re-verified separately at record and
        settlement point of use (MD11).
        """
        start = conn.execute(
            "SELECT seq FROM mediation_events"
            " WHERE generation_id = ? AND request_id = ? AND event_kind = 'send_started'"
            " ORDER BY seq LIMIT 1",
            (generation_id, request_id),
        ).fetchone()
        if start is None:
            return False
        has_arrival = conn.execute(
            "SELECT 1 FROM mediation_arrivals"
            " WHERE generation_id = ? AND request_id = ?",
            (generation_id, request_id)).fetchone() is not None
        if has_arrival:
            arr_ev = conn.execute(
                "SELECT seq FROM mediation_events"
                " WHERE generation_id = ? AND request_id = ?"
                " AND event_kind = 'arrival_recorded' ORDER BY seq LIMIT 1",
                (generation_id, request_id),
            ).fetchone()
            if arr_ev is None or arr_ev["seq"] < start["seq"]:
                return False
        return True

    def _mediation_verify_provenance(self, conn, actor, command_id, generation_id,
                                     kind, reference, expected_fields, now,
                                     authority, reason, expected_observed_at=None):
        """Resolve+verify a typed fact at the point of use (MD11).

        Returns the resolved fact dict; raises AdmissionDenied with
        the given reason on unresolved/mismatched evidence. Fail
        closed: unavailable resolver or any field mismatch refuses.
        """
        from .evidence_resolver import resolve_fact as _resolve_fact

        gen = conn.execute(
            "SELECT * FROM mediation_generations WHERE generation_id = ?",
            (generation_id,),
        ).fetchone()
        admission = conn.execute(
            "SELECT plan_id FROM admissions WHERE admission_id = ?",
            (gen["admission_id"],),
        ).fetchone() if gen is not None else None
        if admission is None:
            raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                "provenance scope unavailable", reason=reason))
        resolved = _resolve_fact(
            kind=kind,
            scope={"product_id": gen["product_id"], "plan_id": admission["plan_id"]},
            reference=reference,
            now=now,
            resolver=self._evidence_resolver,
        )
        if resolved.get("status") != "resolved":
            raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                f"provenance unresolved: {resolved.get('reason')}", reason=reason))
        if resolved.get("source_authority") != authority:
            raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                "provenance authority mismatch", reason=reason))
        fields = resolved.get("fields") or {}
        for key, expected in expected_fields.items():
            if fields.get(key) != expected:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    f"provenance field mismatch: {key}", reason=reason))
        if expected_observed_at is not None:
            try:
                timing_ok = format_time(resolved.get("observed_at")) == \
                    format_time(expected_observed_at)
            except Exception:
                timing_ok = False
            if not timing_ok:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "provenance timing mismatch: observed_at is not bound to the verified fact",
                    reason=reason))
        return resolved

    def mediation_unresolved_reason(self, generation_id):
        return self._mediation_unresolved_reason(self._conn, generation_id)

    def _mediation_active_stops(self, conn, generation_id):
        """Distinct stop reasons raised and not yet cleared (from events)."""
        rows = conn.execute(
            "SELECT event_kind, reason_code FROM mediation_events"
            " WHERE generation_id = ? AND event_kind IN"
            " ('generation_stop_raised', 'generation_resumed') ORDER BY seq",
            (generation_id,),
        ).fetchall()
        active = []
        for row in rows:
            if row["event_kind"] == "generation_stop_raised" and row["reason_code"] not in active:
                active.append(row["reason_code"])
            elif row["event_kind"] == "generation_resumed" and row["reason_code"] in active:
                active.remove(row["reason_code"])
        return active

    def mediation_active_stops(self, generation_id):
        return self._mediation_active_stops(self._conn, generation_id)

    def _mediation_tx_begin_common(self, actor, command_id, payload, now, op):
        try:
            if not (isinstance(command_id, str) and command_id.strip()) or len(command_id) > 200:
                raise InvalidPayload("command_id must be a non-empty string of at most 200 chars")
            if not isinstance(payload, dict):
                raise InvalidPayload("payload must be an object")
            authorize(actor, op, payload.get("product_id"), now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        return payload_digest(payload, 0), format_time(now)

    def _mediation_replay_check(self, conn, actor, command_id, digest, now):
        """Return replay outcome row or None; raise on changed payload. Caller holds tx."""
        seen = conn.execute(
            "SELECT payload_digest FROM idempotencies"
            " WHERE principal_id = ? AND command_id = ?",
            (actor.principal_id, command_id),
        ).fetchone()
        if seen is None:
            return None
        if seen["payload_digest"] != digest:
            conn.execute("ROLLBACK")
            raise self._deny(
                actor, command_id, now,
                ChangedPayload(f"command {command_id} already used with a changed payload"))
        return seen

    def raise_mediation_stop(self, actor, command_id, payload, now):
        """Durably raise one distinct stop reason for a generation."""
        import re as _re

        digest, now_s = self._mediation_tx_begin_common(
            actor, command_id, payload, now, "register_mediation_request")
        try:
            if set(payload) - {"generation_id", "product_id", "reason"}:
                raise InvalidPayload("unknown payload fields")
            for field in ("generation_id", "product_id", "reason"):
                self._mediation_require_str(payload, field)
            if not _re.fullmatch(r"[a-z][a-z0-9_]{0,63}", payload["reason"]):
                raise InvalidPayload("stop reason must be a bounded snake_case code")
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            if self._mediation_replay_check(conn, actor, command_id, digest, now) is not None:
                row = conn.execute(
                    "SELECT generation_id, state FROM mediation_generations"
                    " WHERE generation_id = ?", (payload["generation_id"],)).fetchone()
                conn.execute("COMMIT")
                return {"generation_id": row["generation_id"], "state": row["state"],
                        "reason": payload["reason"], "replayed": True}
            gen = conn.execute(
                "SELECT * FROM mediation_generations WHERE generation_id = ?",
                (payload["generation_id"],),
            ).fetchone()
            if gen is None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, NotFound(
                    "mediation generation not found"))
            if gen["product_id"] != payload["product_id"] or gen["principal_id"] != actor.principal_id:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "stop scope does not match generation", reason="mediation_scope_mismatch"))
            if payload["reason"] in self._mediation_active_stops(conn, payload["generation_id"]):
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "stop reason already active", reason="duplicate_stop"))
            conn.execute(
                "UPDATE mediation_generations SET state = 'stopped', updated_at = ?"
                " WHERE generation_id = ?", (now_s, payload["generation_id"]))
            seq = self._mediation_append_event(
                conn, payload["generation_id"], None, "generation_stop_raised",
                payload["reason"], digest, actor, command_id, now_s)
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, 1, ?)",
                (actor.principal_id, command_id, digest, payload["generation_id"], seq))
            conn.execute("COMMIT")
            return {"generation_id": payload["generation_id"], "state": "stopped",
                    "reason": payload["reason"], "replayed": False}
        except StoreError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def resume_mediation_generation(self, actor, command_id, payload, now):
        """Clear exactly one named stop reason; never launches work."""
        digest, now_s = self._mediation_tx_begin_common(
            actor, command_id, payload, now, "register_mediation_request")
        try:
            if set(payload) - {"generation_id", "product_id", "clears"}:
                raise InvalidPayload("unknown payload fields")
            for field in ("generation_id", "product_id", "clears"):
                self._mediation_require_str(payload, field)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            if self._mediation_replay_check(conn, actor, command_id, digest, now) is not None:
                row = conn.execute(
                    "SELECT generation_id, state FROM mediation_generations"
                    " WHERE generation_id = ?", (payload["generation_id"],)).fetchone()
                conn.execute("COMMIT")
                return {"generation_id": row["generation_id"], "state": row["state"],
                        "cleared": payload["clears"], "replayed": True}
            gen = conn.execute(
                "SELECT * FROM mediation_generations WHERE generation_id = ?",
                (payload["generation_id"],),
            ).fetchone()
            if gen is None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, NotFound(
                    "mediation generation not found"))
            if gen["product_id"] != payload["product_id"] or gen["principal_id"] != actor.principal_id:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "resume scope does not match generation", reason="mediation_scope_mismatch"))
            unresolved = self._mediation_unresolved_reason(
                conn, payload["generation_id"], now=now)
            if unresolved is not None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "unresolved mediation exposure blocks resume", reason=unresolved))
            active_stops = self._mediation_active_stops(conn, payload["generation_id"])
            if payload["clears"] not in active_stops:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "stop reason is not active", reason="unknown_stop"))
            seq = self._mediation_append_event(
                conn, payload["generation_id"], None, "generation_resumed",
                payload["clears"], digest, actor, command_id, now_s)
            remaining = [r for r in active_stops if r != payload["clears"]]
            new_state = "stopped" if remaining else "open"
            conn.execute(
                "UPDATE mediation_generations SET state = ?, updated_at = ?"
                " WHERE generation_id = ?",
                (new_state, now_s, payload["generation_id"]))
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, 1, ?)",
                (actor.principal_id, command_id, digest, payload["generation_id"], seq))
            conn.execute("COMMIT")
            return {"generation_id": payload["generation_id"], "state": new_state,
                    "cleared": payload["clears"], "replayed": False}
        except StoreError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def begin_mediation_send(self, actor, command_id, payload, now):
        """Persist the send-start marker atomically (MD05).

        Revalidates generation state/stops/expiry, reservation state,
        and request state inside one write transaction serialized
        with stop/resume/allocation. No external call happens here;
        the sink crossing is performed by the caller afterwards.
        """
        digest, now_s = self._mediation_tx_begin_common(
            actor, command_id, payload, now, "register_mediation_request")
        try:
            if set(payload) - {"generation_id", "request_id", "product_id"}:
                raise InvalidPayload("unknown payload fields")
            for field in ("generation_id", "request_id", "product_id"):
                self._mediation_require_str(payload, field)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            if self._mediation_replay_check(conn, actor, command_id, digest, now) is not None:
                row = conn.execute(
                    "SELECT generation_id, request_id, allocated_seq, state"
                    " FROM mediation_requests"
                    " WHERE generation_id = ? AND request_id = ? AND created_by = ?",
                    (payload["generation_id"], payload["request_id"], actor.principal_id),
                ).fetchone()
                if row is None:
                    raise self._mediation_deny_in_tx(conn, actor, command_id, now, NotFound(
                        "mediation request not found"))
                conn.execute("COMMIT")
                return {"generation_id": row["generation_id"], "request_id": row["request_id"],
                        "allocated_seq": row["allocated_seq"], "state": row["state"],
                        "replayed": True}
            gen = conn.execute(
                "SELECT * FROM mediation_generations WHERE generation_id = ?",
                (payload["generation_id"],),
            ).fetchone()
            if gen is None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, NotFound(
                    "mediation generation not found"))
            if gen["product_id"] != payload["product_id"] or gen["principal_id"] != actor.principal_id:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "send scope does not match generation", reason="mediation_scope_mismatch"))
            if self._mediation_active_stops(conn, payload["generation_id"]):
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "generation stop is active", reason="stop_active"))
            if gen["state"] != "open":
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "mediation generation is not open", reason="stale_generation"))
            if parse_time(gen["expires_at"]) <= parse_time(now):
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "mediation generation expired", reason="expired"))
            reservation = conn.execute(
                "SELECT state FROM allowance_reservations WHERE reservation_id = ?",
                (gen["reservation_id"],),
            ).fetchone()
            if reservation is None or reservation["state"] != "outstanding":
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "generation reservation is not outstanding",
                    reason="reservation_not_outstanding"))
            req = conn.execute(
                "SELECT * FROM mediation_requests"
                " WHERE generation_id = ? AND request_id = ?",
                (payload["generation_id"], payload["request_id"]),
            ).fetchone()
            if req is None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, NotFound(
                    "mediation request not found"))
            if conn.execute(
                "SELECT settlement_id FROM mediation_settlements"
                " WHERE generation_id = ? AND request_id = ?",
                (payload["generation_id"], payload["request_id"])).fetchone() is not None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "request already settled; cannot send again",
                    reason="already_settled"))
            if conn.execute(
                "SELECT seq FROM mediation_events"
                " WHERE generation_id = ? AND request_id = ?"
                " AND event_kind = 'nonstart_released'",
                (payload["generation_id"], payload["request_id"])).fetchone() is not None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "request already released on verified non-start proof",
                    reason="already_released"))
            if req["state"] in ("active", "returned"):
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "send permit already consumed", reason="permit_consumed"))
            if req["state"] != "allocated":
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "mediation request is not allocated", reason="not_allocated"))
            unresolved = self._mediation_unresolved_reason(
                conn, payload["generation_id"], now=now)
            if unresolved is not None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "unresolved mediation exposure blocks send", reason=unresolved))
            other_active = conn.execute(
                "SELECT request_id FROM mediation_requests"
                " WHERE generation_id = ? AND state = 'active' LIMIT 1",
                (payload["generation_id"],),
            ).fetchone()
            if other_active is not None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "another mediation request is already in flight", reason="in_flight_active"))
            conn.execute(
                "UPDATE mediation_requests SET state = 'active', updated_at = ?"
                " WHERE generation_id = ? AND request_id = ?",
                (now_s, payload["generation_id"], payload["request_id"]))
            seq = self._mediation_append_event(
                conn, payload["generation_id"], payload["request_id"],
                "send_started", None, digest, actor, command_id, now_s)
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, 1, ?)",
                (actor.principal_id, command_id, digest, payload["request_id"], seq))
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
            return {"generation_id": payload["generation_id"],
                    "request_id": payload["request_id"],
                    "allocated_seq": req["allocated_seq"], "state": "active",
                    "event_seq": seq, "replayed": False}
        except StoreError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def complete_mediation_send(self, actor, command_id, payload, now):
        """Record sender return for the in-flight request (no arrival claim)."""
        digest, now_s = self._mediation_tx_begin_common(
            actor, command_id, payload, now, "register_mediation_request")
        try:
            if set(payload) - {"generation_id", "request_id", "product_id"}:
                raise InvalidPayload("unknown payload fields")
            for field in ("generation_id", "request_id", "product_id"):
                self._mediation_require_str(payload, field)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            if self._mediation_replay_check(conn, actor, command_id, digest, now) is not None:
                row = conn.execute(
                    "SELECT generation_id, request_id, allocated_seq, state"
                    " FROM mediation_requests"
                    " WHERE generation_id = ? AND request_id = ? AND created_by = ?",
                    (payload["generation_id"], payload["request_id"], actor.principal_id),
                ).fetchone()
                conn.execute("COMMIT")
                return {"generation_id": row["generation_id"], "request_id": row["request_id"],
                        "allocated_seq": row["allocated_seq"], "state": row["state"],
                        "replayed": True}
            req = conn.execute(
                "SELECT * FROM mediation_requests"
                " WHERE generation_id = ? AND request_id = ?",
                (payload["generation_id"], payload["request_id"]),
            ).fetchone()
            if req is None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, NotFound(
                    "mediation request not found"))
            if req["created_by"] != actor.principal_id:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "complete scope does not match request", reason="mediation_scope_mismatch"))
            if req["state"] not in ("active", "arrived"):
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "mediation request is not in flight", reason="not_in_flight"))
            conn.execute(
                "UPDATE mediation_requests SET state = 'returned', updated_at = ?"
                " WHERE generation_id = ? AND request_id = ?",
                (now_s, payload["generation_id"], payload["request_id"]))
            seq = self._mediation_append_event(
                conn, payload["generation_id"], payload["request_id"],
                "sender_returned", None, digest, actor, command_id, now_s)
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, 1, ?)",
                (actor.principal_id, command_id, digest, payload["request_id"], seq))
            conn.execute("COMMIT")
            return {"generation_id": payload["generation_id"],
                    "request_id": payload["request_id"],
                    "allocated_seq": req["allocated_seq"], "state": "returned",
                    "event_seq": seq, "replayed": False}
        except StoreError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def _mediation_gen_req(self, conn, generation_id):
        return conn.execute(
            "SELECT * FROM mediation_generations WHERE generation_id = ?",
            (generation_id,),
        ).fetchone()

    def _mediation_scope_check(self, conn, actor, command_id, now, gen, payload):
        if gen is None:
            raise self._mediation_deny_in_tx(conn, actor, command_id, now, NotFound(
                "mediation generation not found"))
        if gen["product_id"] != payload["product_id"] or gen["principal_id"] != actor.principal_id:
            raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                "mediation scope does not match generation", reason="mediation_scope_mismatch"))

    def record_mediation_arrival(self, actor, command_id, payload, now):
        """Record an independent endpoint arrival (only arrival source)."""
        digest, now_s = self._mediation_tx_begin_common(
            actor, command_id, payload, now, "register_mediation_request")
        try:
            if set(payload) - {"generation_id", "request_id", "product_id",
                               "endpoint_id", "endpoint_digest", "observed_at",
                               "arrival_ref"}:
                raise InvalidPayload("unknown payload fields")
            for field in ("generation_id", "request_id", "product_id", "endpoint_id",
                          "arrival_ref"):
                self._mediation_require_str(payload, field)
            self._mediation_validate_digest(payload.get("endpoint_digest"), "endpoint_digest")
            observed_at = payload.get("observed_at", now_s)
            parse_time(observed_at)
            if parse_time(observed_at) > parse_time(now):
                raise AdmissionDenied("arrival observed in the future", reason="stale_evidence")
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            if self._mediation_replay_check(conn, actor, command_id, digest, now) is not None:
                row = conn.execute(
                    "SELECT * FROM mediation_arrivals WHERE generation_id = ? AND request_id = ?",
                    (payload["generation_id"], payload["request_id"])).fetchone()
                conn.execute("COMMIT")
                return {"generation_id": payload["generation_id"],
                        "request_id": payload["request_id"],
                        "arrival_id": row["arrival_id"] if row else None,
                        "replayed": True}
            gen = self._mediation_gen_req(conn, payload["generation_id"])
            self._mediation_scope_check(conn, actor, command_id, now, gen, payload)
            req = conn.execute(
                "SELECT * FROM mediation_requests"
                " WHERE generation_id = ? AND request_id = ?",
                (payload["generation_id"], payload["request_id"]),
            ).fetchone()
            if req is None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, NotFound(
                    "mediation request not found"))
            if req["state"] not in ("active", "arrived", "returned", "ambiguous"):
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "arrival recorded before send-start", reason="not_started"))
            existing = conn.execute(
                "SELECT arrival_id FROM mediation_arrivals"
                " WHERE generation_id = ? AND request_id = ?",
                (payload["generation_id"], payload["request_id"])).fetchone()
            if existing is not None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "arrival already recorded for request", reason="duplicate_arrival"))
            if not self._mediation_send_start_ok(
                    conn, payload["generation_id"], payload["request_id"]):
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "no authentic committed send-start for this request",
                    reason="send_start_missing"))
            self._mediation_verify_provenance(
                conn, actor, command_id, payload["generation_id"], "mediation_arrival",
                {"source_id": payload["arrival_ref"]},
                {"generation_id": payload["generation_id"],
                 "request_id": payload["request_id"],
                 "endpoint_id": payload["endpoint_id"],
                 "endpoint_digest": payload["endpoint_digest"]},
                now, "synthetic_endpoint", "arrival_provenance_unverified",
                expected_observed_at=observed_at)
            arrival_id = f"arr-{payload['generation_id']}-{payload['request_id']}"
            conn.execute(
                "INSERT INTO mediation_arrivals (arrival_id, generation_id, request_id,"
                " arrival_ref, endpoint_id, endpoint_digest, observed_at, command_id,"
                " created_by, grant_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (arrival_id, payload["generation_id"], payload["request_id"],
                 payload["arrival_ref"],
                 payload["endpoint_id"], payload["endpoint_digest"],
                 format_time(observed_at), command_id, actor.principal_id,
                 actor.grant_id, now_s))
            if req["state"] in ("active", "ambiguous"):
                conn.execute(
                    "UPDATE mediation_requests SET state = 'arrived', updated_at = ?"
                    " WHERE generation_id = ? AND request_id = ?",
                    (now_s, payload["generation_id"], payload["request_id"]))
            seq = self._mediation_append_event(
                conn, payload["generation_id"], payload["request_id"],
                "arrival_recorded", None, digest, actor, command_id, now_s)
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, 1, ?)",
                (actor.principal_id, command_id, digest, payload["request_id"], seq))
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
            return {"generation_id": payload["generation_id"],
                    "request_id": payload["request_id"], "arrival_id": arrival_id,
                    "replayed": False}
        except StoreError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def record_mediation_billing_fact(self, actor, command_id, payload, now):
        """Record (or correct) an independent billing fact. Amount must be 0."""
        digest, now_s = self._mediation_tx_begin_common(
            actor, command_id, payload, now, "register_mediation_request")
        try:
            if set(payload) - {"generation_id", "request_id", "product_id", "billing_id",
                               "amount", "currency", "source_digest", "observed_at",
                               "corrects_billing_id"}:
                raise InvalidPayload("unknown payload fields")
            for field in ("generation_id", "request_id", "product_id", "billing_id", "currency"):
                self._mediation_require_str(payload, field)
            self._mediation_validate_digest(payload.get("source_digest"), "source_digest")
            amount = payload.get("amount")
            if not isinstance(amount, int) or isinstance(amount, bool):
                raise InvalidPayload("amount must be an integer")
            if amount != 0:
                raise AdmissionDenied("unexpected mediation charge", reason="unexpected_cost")
            observed_at = payload.get("observed_at", now_s)
            parse_time(observed_at)
            if parse_time(observed_at) > parse_time(now):
                raise AdmissionDenied("billing fact observed in the future", reason="stale_evidence")
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            if self._mediation_replay_check(conn, actor, command_id, digest, now) is not None:
                conn.execute("COMMIT")
                return {"generation_id": payload["generation_id"],
                        "request_id": payload["request_id"],
                        "billing_id": payload["billing_id"], "replayed": True}
            gen = self._mediation_gen_req(conn, payload["generation_id"])
            self._mediation_scope_check(conn, actor, command_id, now, gen, payload)
            req = conn.execute(
                "SELECT request_id FROM mediation_requests"
                " WHERE generation_id = ? AND request_id = ?",
                (payload["generation_id"], payload["request_id"])).fetchone()
            if req is None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, NotFound(
                    "mediation request not found"))
            if conn.execute(
                "SELECT billing_id FROM mediation_billing_facts WHERE billing_id = ?",
                (payload["billing_id"],)).fetchone() is not None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "billing fact id already recorded", reason="duplicate_billing_fact"))
            self._mediation_verify_provenance(
                conn, actor, command_id, payload["generation_id"], "mediation_billing",
                {"source_id": payload["billing_id"]},
                {"generation_id": payload["generation_id"],
                 "request_id": payload["request_id"],
                 "amount": amount, "currency": payload["currency"],
                 "source_digest": payload["source_digest"]},
                now, "synthetic_billing", "billing_provenance_unverified",
                expected_observed_at=observed_at)
            version = 1
            corrects = payload.get("corrects_billing_id")
            if corrects:
                prior = conn.execute(
                    "SELECT * FROM mediation_billing_facts WHERE billing_id = ?",
                    (corrects,)).fetchone()
                if prior is None or prior["generation_id"] != payload["generation_id"] \
                        or prior["request_id"] != payload["request_id"]:
                    raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                        "correction target does not match request", reason="mediation_scope_mismatch"))
                if prior["consumed"]:
                    raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                        "cannot correct a settled billing fact", reason="correction_after_settlement"))
                version = int(prior["version"]) + 1
                conn.execute(
                    "UPDATE mediation_billing_facts SET effective = 0 WHERE billing_id = ?",
                    (corrects,))
            conn.execute(
                "INSERT INTO mediation_billing_facts (billing_id, generation_id, request_id,"
                " amount, currency, source_digest, corrects_billing_id, version, effective,"
                " consumed, observed_at, command_id, created_by, grant_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?, ?, ?)",
                (payload["billing_id"], payload["generation_id"], payload["request_id"],
                 amount, payload["currency"], payload["source_digest"], corrects, version,
                 format_time(observed_at), command_id, actor.principal_id,
                 actor.grant_id, now_s))
            kind = "billing_corrected" if corrects else "billing_fact_recorded"
            seq = self._mediation_append_event(
                conn, payload["generation_id"], payload["request_id"],
                kind, None, digest, actor, command_id, now_s)
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, 1, ?)",
                (actor.principal_id, command_id, digest, payload["request_id"], seq))
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
            return {"generation_id": payload["generation_id"],
                    "request_id": payload["request_id"],
                    "billing_id": payload["billing_id"], "version": version,
                    "replayed": False}
        except StoreError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def reconcile_mediation_request(self, actor, command_id, payload, now):
        """Settle one arrived request from its effective billing fact (once)."""
        digest, now_s = self._mediation_tx_begin_common(
            actor, command_id, payload, now, "register_mediation_request")
        try:
            if set(payload) - {"generation_id", "request_id", "product_id"}:
                raise InvalidPayload("unknown payload fields")
            for field in ("generation_id", "request_id", "product_id"):
                self._mediation_require_str(payload, field)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            if self._mediation_replay_check(conn, actor, command_id, digest, now) is not None:
                row = conn.execute(
                    "SELECT settlement_id, billing_id, amount FROM mediation_settlements"
                    " WHERE generation_id = ? AND request_id = ?",
                    (payload["generation_id"], payload["request_id"])).fetchone()
                conn.execute("COMMIT")
                return {"generation_id": payload["generation_id"],
                        "request_id": payload["request_id"],
                        "settlement_id": row["settlement_id"] if row else None,
                        "billing_id": row["billing_id"] if row else None,
                        "replayed": True}
            gen = self._mediation_gen_req(conn, payload["generation_id"])
            self._mediation_scope_check(conn, actor, command_id, now, gen, payload)
            req = conn.execute(
                "SELECT * FROM mediation_requests"
                " WHERE generation_id = ? AND request_id = ?",
                (payload["generation_id"], payload["request_id"])).fetchone()
            if req is None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, NotFound(
                    "mediation request not found"))
            existing = conn.execute(
                "SELECT settlement_id FROM mediation_settlements"
                " WHERE generation_id = ? AND request_id = ?",
                (payload["generation_id"], payload["request_id"])).fetchone()
            if existing is not None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "request already settled", reason="duplicate_settlement"))
            arrival = conn.execute(
                "SELECT arrival_id FROM mediation_arrivals"
                " WHERE generation_id = ? AND request_id = ?",
                (payload["generation_id"], payload["request_id"])).fetchone()
            if arrival is None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "no independent arrival to settle", reason="billing_without_arrival"))
            if not self._mediation_send_start_ok(
                    conn, payload["generation_id"], payload["request_id"]):
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "no authentic committed send-start for this arrival",
                    reason="send_start_missing"))
            # Point-of-use provenance re-verification (MD11): both
            # the arrival and the candidate billing fact must still
            # resolve to matching protected observations.
            arrival_row = conn.execute(
                "SELECT * FROM mediation_arrivals"
                " WHERE generation_id = ? AND request_id = ?",
                (payload["generation_id"], payload["request_id"])).fetchone()
            if not arrival_row["arrival_ref"]:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "arrival lacks provenance reference", reason="arrival_provenance_unverified"))
            self._mediation_verify_provenance(
                conn, actor, command_id, payload["generation_id"], "mediation_arrival",
                {"source_id": arrival_row["arrival_ref"]},
                {"generation_id": payload["generation_id"],
                 "request_id": payload["request_id"],
                 "endpoint_id": arrival_row["endpoint_id"],
                 "endpoint_digest": arrival_row["endpoint_digest"]},
                now, "synthetic_endpoint", "arrival_provenance_unverified",
                expected_observed_at=arrival_row["observed_at"])
            fact = conn.execute(
                "SELECT * FROM mediation_billing_facts"
                " WHERE generation_id = ? AND request_id = ? AND effective = 1"
                " AND consumed = 0 ORDER BY version DESC, rowid ASC LIMIT 1",
                (payload["generation_id"], payload["request_id"])).fetchone()
            if fact is not None:
                self._mediation_verify_provenance(
                    conn, actor, command_id, payload["generation_id"], "mediation_billing",
                    {"source_id": fact["billing_id"]},
                    {"generation_id": payload["generation_id"],
                     "request_id": payload["request_id"],
                     "amount": int(fact["amount"]), "currency": fact["currency"],
                     "source_digest": fact["source_digest"]},
                    now, "synthetic_billing", "billing_provenance_unverified",
                    expected_observed_at=fact["observed_at"])
            if fact is None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "no effective billing fact for arrival", reason="billing_missing"))
            settlement_id = f"settle-{payload['generation_id']}-{payload['request_id']}"
            conn.execute(
                "INSERT INTO mediation_settlements (settlement_id, generation_id, request_id,"
                " billing_id, amount, command_id, created_by, grant_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (settlement_id, payload["generation_id"], payload["request_id"],
                 fact["billing_id"], int(fact["amount"]), command_id,
                 actor.principal_id, actor.grant_id, now_s))
            conn.execute(
                "UPDATE mediation_billing_facts SET consumed = 1 WHERE billing_id = ?",
                (fact["billing_id"],))
            conn.execute(
                "UPDATE mediation_requests SET state = 'billed', updated_at = ?"
                " WHERE generation_id = ? AND request_id = ?",
                (now_s, payload["generation_id"], payload["request_id"]))
            seq = self._mediation_append_event(
                conn, payload["generation_id"], payload["request_id"],
                "settlement_posted", None, digest, actor, command_id, now_s)
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, 1, ?)",
                (actor.principal_id, command_id, digest, payload["request_id"], seq))
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
            return {"generation_id": payload["generation_id"],
                    "request_id": payload["request_id"],
                    "settlement_id": settlement_id, "billing_id": fact["billing_id"],
                    "amount": int(fact["amount"]), "replayed": False}
        except StoreError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def release_mediation_request(self, actor, command_id, payload, now):
        """Release a request only on independently verified non-start proof."""
        digest, now_s = self._mediation_tx_begin_common(
            actor, command_id, payload, now, "register_mediation_request")
        try:
            if set(payload) - {"generation_id", "request_id", "product_id", "proof_digest"}:
                raise InvalidPayload("unknown payload fields")
            for field in ("generation_id", "request_id", "product_id"):
                self._mediation_require_str(payload, field)
            self._mediation_validate_digest(payload.get("proof_digest"), "proof_digest")
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            if self._mediation_replay_check(conn, actor, command_id, digest, now) is not None:
                row = conn.execute(
                    "SELECT state FROM mediation_requests"
                    " WHERE generation_id = ? AND request_id = ?",
                    (payload["generation_id"], payload["request_id"])).fetchone()
                conn.execute("COMMIT")
                return {"generation_id": payload["generation_id"],
                        "request_id": payload["request_id"],
                        "state": row["state"] if row else None, "replayed": True}
            gen = self._mediation_gen_req(conn, payload["generation_id"])
            self._mediation_scope_check(conn, actor, command_id, now, gen, payload)
            req = conn.execute(
                "SELECT * FROM mediation_requests"
                " WHERE generation_id = ? AND request_id = ?",
                (payload["generation_id"], payload["request_id"])).fetchone()
            if req is None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, NotFound(
                    "mediation request not found"))
            if conn.execute(
                "SELECT arrival_id FROM mediation_arrivals"
                " WHERE generation_id = ? AND request_id = ?",
                (payload["generation_id"], payload["request_id"])).fetchone() is not None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "arrival exists; non-start release impossible", reason="arrival_exists"))
            if conn.execute(
                "SELECT seq FROM mediation_events"
                " WHERE generation_id = ? AND request_id = ?"
                " AND event_kind IN ('send_started', 'sender_returned')",
                (payload["generation_id"], payload["request_id"])).fetchone() is not None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "durable send evidence contradicts verified non-start proof",
                    reason="contradictory_evidence"))
            if req["state"] not in ("allocated", "active", "ambiguous", "arrived"):
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "request cannot be released from current state",
                    reason="mediation_scope_mismatch"))
            conn.execute(
                "UPDATE mediation_requests SET state = 'released', updated_at = ?"
                " WHERE generation_id = ? AND request_id = ?",
                (now_s, payload["generation_id"], payload["request_id"]))
            seq = self._mediation_append_event(
                conn, payload["generation_id"], payload["request_id"],
                "nonstart_released", "verified_no_start", digest, actor, command_id, now_s)
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, 1, ?)",
                (actor.principal_id, command_id, digest, payload["request_id"], seq))
            conn.execute("COMMIT")
            return {"generation_id": payload["generation_id"],
                    "request_id": payload["request_id"], "state": "released",
                    "replayed": False}
        except StoreError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def recover_mediation_generation(self, actor, command_id, payload, now):
        """Recovery scan after reopen: active sends become arrived/ambiguous.

        Never sends, retries, or clears stops. Idempotent: a second
        scan finds nothing new. Returns recovered request ids.
        """
        digest, now_s = self._mediation_tx_begin_common(
            actor, command_id, payload, now, "register_mediation_request")
        try:
            if set(payload) - {"generation_id", "product_id"}:
                raise InvalidPayload("unknown payload fields")
            for field in ("generation_id", "product_id"):
                self._mediation_require_str(payload, field)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            if self._mediation_replay_check(conn, actor, command_id, digest, now) is not None:
                conn.execute("COMMIT")
                return {"generation_id": payload["generation_id"], "recovered": [],
                        "replayed": True}
            gen = self._mediation_gen_req(conn, payload["generation_id"])
            self._mediation_scope_check(conn, actor, command_id, now, gen, payload)
            recovered = []
            actives = conn.execute(
                "SELECT * FROM mediation_requests"
                " WHERE generation_id = ? AND state IN ('active', 'arrived')"
                " ORDER BY allocated_seq",
                (payload["generation_id"],)).fetchall()
            for req in actives:
                has_arrival = conn.execute(
                    "SELECT 1 FROM mediation_arrivals"
                    " WHERE generation_id = ? AND request_id = ?",
                    (payload["generation_id"], req["request_id"])).fetchone() is not None
                new_state = "arrived" if has_arrival else "ambiguous"
                conn.execute(
                    "UPDATE mediation_requests SET state = ?, updated_at = ?"
                    " WHERE generation_id = ? AND request_id = ?",
                    (new_state, now_s, payload["generation_id"], req["request_id"]))
                self._mediation_append_event(
                    conn, payload["generation_id"], req["request_id"],
                    "exposure_preserved", "ambiguous_delivery",
                    payload_digest({"generation_id": payload["generation_id"],
                                    "request_id": req["request_id"],
                                    "state": new_state}, 0),
                    actor, command_id, now_s)
                recovered.append(req["request_id"])
            seq = self._mediation_append_event(
                conn, payload["generation_id"], None,
                "recovery_scanned", None, digest, actor, command_id, now_s)
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, 1, ?)",
                (actor.principal_id, command_id, digest, payload["generation_id"], seq))
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
            return {"generation_id": payload["generation_id"],
                    "recovered": recovered, "replayed": False}
        except StoreError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def get_mediation_arrival(self, generation_id, request_id):
        row = self._conn.execute(
            "SELECT * FROM mediation_arrivals"
            " WHERE generation_id = ? AND request_id = ?",
            (generation_id, request_id)).fetchone()
        return dict(row) if row is not None else None

    def list_mediation_billing_facts(self, generation_id, request_id=None):
        if request_id is None:
            rows = self._conn.execute(
                "SELECT * FROM mediation_billing_facts WHERE generation_id = ?"
                " ORDER BY created_at, billing_id", (generation_id,)).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM mediation_billing_facts"
                " WHERE generation_id = ? AND request_id = ? ORDER BY version",
                (generation_id, request_id)).fetchall()
        return [dict(r) for r in rows]

    def get_mediation_settlement(self, generation_id, request_id):
        row = self._conn.execute(
            "SELECT * FROM mediation_settlements"
            " WHERE generation_id = ? AND request_id = ?",
            (generation_id, request_id)).fetchone()
        return dict(row) if row is not None else None

    def close_mediation_generation(self, actor, command_id, payload, now):
        """Close a generation only when every request is terminal (MD07)."""
        digest, now_s = self._mediation_tx_begin_common(
            actor, command_id, payload, now, "register_mediation_request")
        try:
            if set(payload) - {"generation_id", "product_id"}:
                raise InvalidPayload("unknown payload fields")
            for field in ("generation_id", "product_id"):
                self._mediation_require_str(payload, field)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            if self._mediation_replay_check(conn, actor, command_id, digest, now) is not None:
                row = conn.execute(
                    "SELECT state FROM mediation_generations WHERE generation_id = ?",
                    (payload["generation_id"],)).fetchone()
                conn.execute("COMMIT")
                return {"generation_id": payload["generation_id"],
                        "state": row["state"] if row else None, "replayed": True}
            gen = self._mediation_gen_req(conn, payload["generation_id"])
            self._mediation_scope_check(conn, actor, command_id, now, gen, payload)
            if gen["state"] != "open":
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "mediation generation is not open", reason="stale_generation"))
            if self._mediation_unresolved_reason(
                    conn, payload["generation_id"], now=now) is not None:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "unresolved mediation exposure blocks closure",
                    reason=self._mediation_unresolved_reason(
                        conn, payload["generation_id"], now=now)))
            for req_row in conn.execute(
                "SELECT request_id FROM mediation_requests"
                " WHERE generation_id = ? AND state IN ('billed', 'arrived')",
                (payload["generation_id"],)).fetchall():
                if not self._mediation_send_start_ok(
                        conn, payload["generation_id"], req_row["request_id"]):
                    raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                        "terminal request lacks authentic send-start evidence",
                        reason="send_start_missing"))
            pending = conn.execute(
                "SELECT COUNT(*) FROM mediation_requests"
                " WHERE generation_id = ? AND state NOT IN ('billed', 'released')",
                (payload["generation_id"],)).fetchone()[0]
            if pending:
                raise self._mediation_deny_in_tx(conn, actor, command_id, now, AdmissionDenied(
                    "generation has non-terminal requests", reason="generation_not_closable"))
            conn.execute(
                "UPDATE mediation_generations SET state = 'closed', updated_at = ?"
                " WHERE generation_id = ?", (now_s, payload["generation_id"]))
            seq = self._mediation_append_event(
                conn, payload["generation_id"], None, "generation_closed",
                None, digest, actor, command_id, now_s)
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, 1, ?)",
                (actor.principal_id, command_id, digest, payload["generation_id"], seq))
            conn.execute("COMMIT")
            return {"generation_id": payload["generation_id"], "state": "closed",
                    "replayed": False}
        except StoreError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise

    def get_mediation_generation(self, generation_id):
        row = self._conn.execute(
            "SELECT * FROM mediation_generations WHERE generation_id = ?", (generation_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def get_mediation_request(self, generation_id, request_id):
        row = self._conn.execute(
            "SELECT * FROM mediation_requests WHERE generation_id = ? AND request_id = ?",
            (generation_id, request_id),
        ).fetchone()
        return dict(row) if row is not None else None

    def list_mediation_requests(self, generation_id):
        rows = self._conn.execute(
            "SELECT * FROM mediation_requests WHERE generation_id = ? ORDER BY allocated_seq",
            (generation_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_mediation_events(self, generation_id):
        rows = self._conn.execute(
            "SELECT event_id, generation_id, request_id, seq, event_kind, reason_code,"
            " payload_digest, actor_id, grant_id, command_id, created_at"
            " FROM mediation_events WHERE generation_id = ? ORDER BY seq",
            (generation_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def close(self):
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    # -- internal helpers -------------------------------------------------

    def _audit_denial(self, external_id, principal_id, command_id, code, now):
        self._conn.execute(
            "INSERT INTO audit (created_at, external_id, principal_id, command_id, code)"
            " VALUES (?, ?, ?, ?, ?)",
            (format_time(now), external_id, principal_id or "unresolved", command_id, code),
        )

    def audit_external_denial(self, external_id, command_id, code, now):
        """Record a denial whose principal could not be resolved (CLI path)."""
        self._audit_denial(external_id, None, command_id, code, format_time(now))

    def _deny(self, actor, command_id, now, error):
        self._audit_denial(
            actor.external_id if actor else "unresolved",
            actor.principal_id if actor else None,
            command_id,
            error.code,
            now,
        )
        return error

    # -- commands -----------------------------------------------------------

    def create_request(
        self,
        actor,
        command_id,
        payload,
        now,
        expected_version=0,
        correlation_id=None,
        reason=None,
    ):
        """Create a request in one transaction (current row + fact + pending op).

        Identical authorized replays return the original outcome with
        ``replayed: True`` and write nothing; the replayed outcome's
        ``head_sequence`` is the stored outcome sequence, not a live
        read. Returns a dict with request_id, version, sequence,
        head_sequence, replayed.
        """
        correlation_id = correlation_id or command_id
        try:
            if not (isinstance(command_id, str) and command_id.strip()) or len(command_id) > 200:
                raise InvalidPayload(
                    "command_id must be a non-empty string of at most 200 chars"
                )
            if not isinstance(correlation_id, str) or len(correlation_id) > 200:
                raise InvalidPayload("correlation_id exceeds 200 characters")
            if reason is not None and (not isinstance(reason, str) or len(reason) > 200):
                raise InvalidPayload("reason must be a string of at most 200 characters")
            self._validate_create_payload(payload)
            authorize(actor, "create_request", payload["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, expected_version)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = conn.execute(
                "SELECT payload_digest, request_id, outcome_version, outcome_sequence"
                " FROM idempotencies WHERE principal_id = ? AND command_id = ?",
                (actor.principal_id, command_id),
            ).fetchone()
            if seen is not None:
                if seen["payload_digest"] != digest:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor,
                        command_id,
                        now,
                        ChangedPayload(
                            f"command {command_id} already used with a changed payload"
                        ),
                    )
                outcome = {
                    "request_id": seen["request_id"],
                    "version": seen["outcome_version"],
                    "sequence": seen["outcome_sequence"],
                    "head_sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome

            existing = conn.execute(
                "SELECT product_id, version FROM requests WHERE request_id = ?",
                (payload["request_id"],),
            ).fetchone()
            current_version = existing["version"] if existing else 0
            if existing is not None and existing["product_id"] not in actor.products:
                # Do not leak existence/version across product scopes.
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor,
                    command_id,
                    now,
                    Forbidden("request_id conflicts with an existing request"),
                )
            if existing is not None:
                conn.execute("ROLLBACK")
                if expected_version != current_version:
                    raise self._deny(
                        actor,
                        command_id,
                        now,
                        StaleVersion(
                            f"request {payload['request_id']} is at version {current_version}",
                            current_version=current_version,
                        ),
                    )
                raise self._deny(
                    actor,
                    command_id,
                    now,
                    RequestExists(
                        f"request {payload['request_id']} already exists",
                        current_version=current_version,
                    ),
                )
            if expected_version != 0:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor,
                    command_id,
                    now,
                    StaleVersion(
                        f"new request {payload['request_id']} expects version 0, "
                        f"got {expected_version}",
                        current_version=0,
                    ),
                )

            conn.execute(
                "INSERT INTO requests (request_id, product_id, title, state, version,"
                " created_at, updated_at) VALUES (?, ?, ?, 'draft', 1, ?, ?)",
                (payload["request_id"], payload["product_id"], payload["title"], now_s, now_s),
            )
            self._fault_hook("after_request_insert")
            cursor = conn.execute(
                "INSERT INTO facts (request_id, kind, actor_id, actor_kind, grant_id,"
                " command_id, correlation_id, payload_digest, before_version, after_version,"
                " reason, created_at)"
                " VALUES (?, 'request_created', ?, ?, ?, ?, ?, ?, 0, 1, ?, ?)",
                (
                    payload["request_id"],
                    actor.principal_id,
                    actor.kind,
                    actor.grant_id,
                    command_id,
                    correlation_id,
                    digest,
                    reason,
                    now_s,
                ),
            )
            sequence = cursor.lastrowid
            self._fault_hook("after_fact_insert")
            conn.execute(
                "INSERT INTO pending_operations (operation_id, operation_type, status,"
                " request_id, product_id, created_sequence, created_at)"
                " VALUES (?, 'register_work_context', 'pending', ?, ?, ?, ?)",
                (f"op-{sequence}", payload["request_id"], payload["product_id"], sequence, now_s),
            )
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, 1, ?)",
                (actor.principal_id, command_id, digest, payload["request_id"], sequence),
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "request_id": payload["request_id"],
            "version": 1,
            "sequence": sequence,
            "head_sequence": sequence,
            "replayed": False,
        }

    @staticmethod
    def _validate_create_payload(payload):
        if not isinstance(payload, dict):
            raise InvalidPayload("payload must be an object")
        claims = IDENTITY_CLAIM_FIELDS & set(payload)
        if claims:
            raise InvalidPayload(
                f"identity claims are not accepted in payloads: {sorted(claims)}"
            )
        unknown = set(payload) - PAYLOAD_FIELDS
        if unknown:
            raise InvalidPayload(f"unknown payload fields: {sorted(unknown)}")
        for field in sorted(PAYLOAD_FIELDS):
            value = payload.get(field)
            if not (isinstance(value, str) and value.strip()):
                raise InvalidPayload(f"payload.{field} must be a non-empty string")
            if len(value) > 200:
                raise InvalidPayload(f"payload.{field} exceeds 200 characters")

    def get_request(self, actor, request_id, now):
        """Read a request by ID at its recorded sequence (grant-checked).

        ``sequence`` is the request's last fact; ``head_sequence`` is
        the live global head at read time (unlike create outcomes,
        whose head is the stored outcome sequence).
        """
        try:
            authorize(actor, "read_request", None, now)
        except StoreError as exc:
            raise self._deny(actor, f"read:{request_id}", now, exc) from exc
        row = self._conn.execute(
            "SELECT * FROM requests WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is None or row["product_id"] not in actor.products:
            # Uniform denial: out-of-scope existence is indistinguishable
            # from absence.
            raise self._deny(
                actor, f"read:{request_id}", now, NotFound(f"request {request_id} not found")
            )
        last = self._conn.execute(
            "SELECT COALESCE(MAX(sequence), 0) AS seq FROM facts WHERE request_id = ?",
            (request_id,),
        ).fetchone()["seq"]
        return {
            "request_id": row["request_id"],
            "product_id": row["product_id"],
            "title": row["title"],
            "state": row["state"],
            "version": row["version"],
            "sequence": last,
            "head_sequence": self._head_sequence(),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    # -- authoritative context (P02) -----------------------------------------

    def register_source(self, actor, command_id, payload, now, reason=None):
        """Register one immutable source revision (supersession explicit).

        ``supersedes_revision`` must equal the current maximum revision
        (0 for a first registration). Identical authorized replays
        return the original outcome; changed payloads are rejected.
        """
        try:
            if not (isinstance(command_id, str) and command_id.strip()) or len(command_id) > 200:
                raise InvalidPayload("command_id must be a non-empty string of at most 200 chars")
            self._validate_source_payload(payload)
            authorize(actor, "register_source", payload["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        expected = payload.get("supersedes_revision", 0)
        digest = payload_digest(payload, expected)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = conn.execute(
                "SELECT payload_digest, request_id, outcome_version, outcome_sequence"
                " FROM idempotencies WHERE principal_id = ? AND command_id = ?",
                (actor.principal_id, command_id),
            ).fetchone()
            if seen is not None:
                if seen["payload_digest"] != digest:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        ChangedPayload(f"command {command_id} already used with a changed payload"),
                    )
                outcome = {
                    "source_id": seen["request_id"],
                    "revision": seen["outcome_version"],
                    "sequence": seen["outcome_sequence"],
                    "head_sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            if payload["scope_type"] == "work":
                scope_request = conn.execute(
                    "SELECT product_id FROM requests WHERE request_id = ?",
                    (payload["scope_id"],),
                ).fetchone()
                if (
                    scope_request is None
                    or scope_request["product_id"] != payload["product_id"]
                ):
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        NotFound(f"work scope {payload.get('scope_id')} not found"),
                    )
            current_max = conn.execute(
                "SELECT COALESCE(MAX(revision), 0) AS rev FROM sources"
                " WHERE product_id = ? AND source_id = ?",
                (payload["product_id"], payload["source_id"]),
            ).fetchone()["rev"]
            if current_max != expected:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    StaleVersion(
                        f"source {payload['source_id']} is at revision {current_max}",
                        current_version=current_max,
                    ),
                )
            revision = current_max + 1
            conn.execute(
                "INSERT INTO sources (source_id, revision, product_id, scope_type, scope_id,"
                " locator, digest, authority_class, custodian, selector, effective_from,"
                " supersedes_revision, audience, registered_by, grant_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    payload["source_id"], revision, payload["product_id"],
                    payload["scope_type"], payload.get("scope_id") or payload["product_id"],
                    payload["locator"], payload["digest"], payload["authority_class"],
                    payload["custodian"], payload.get("selector"),
                    payload.get("effective_from"), expected,
                    payload.get("audience") or "operators",
                    actor.principal_id, actor.grant_id, now_s,
                ),
            )
            self._fault_hook("after_source_insert")
            kind = "source_registered" if revision == 1 else "source_superseded"
            cursor = conn.execute(
                "INSERT INTO facts (request_id, kind, actor_id, actor_kind, grant_id,"
                " command_id, correlation_id, payload_digest, before_version, after_version,"
                " reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    payload["source_id"], kind, actor.principal_id, actor.kind,
                    actor.grant_id, command_id, command_id, digest,
                    current_max, revision, reason, now_s,
                ),
            )
            sequence = cursor.lastrowid
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, ?, ?)",
                (actor.principal_id, command_id, digest, payload["source_id"], revision, sequence),
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "source_id": payload["source_id"],
            "revision": revision,
            "sequence": sequence,
            "head_sequence": sequence,
            "replayed": False,
        }

    @staticmethod
    def _validate_source_payload(payload):
        if not isinstance(payload, dict):
            raise InvalidPayload("payload must be an object")
        claims = IDENTITY_CLAIM_FIELDS & set(payload)
        if claims:
            raise InvalidPayload(f"identity claims are not accepted in payloads: {sorted(claims)}")
        allowed = {
            "source_id", "product_id", "scope_type", "scope_id", "locator",
            "digest", "authority_class", "custodian", "selector",
            "effective_from", "supersedes_revision", "audience",
        }
        unknown = set(payload) - allowed
        if unknown:
            raise InvalidPayload(f"unknown payload fields: {sorted(unknown)}")
        for field in ("source_id", "product_id", "locator", "custodian"):
            value = payload.get(field)
            if not (isinstance(value, str) and value.strip()):
                raise InvalidPayload(f"payload.{field} must be a non-empty string")
            if len(value) > 200:
                raise InvalidPayload(f"payload.{field} exceeds 200 characters")
        if payload.get("scope_type") not in ("product", "work"):
            raise InvalidPayload(
                "payload.scope_type must be product or work in this slice"
            )
        if payload["scope_type"] == "work" and not (
            isinstance(payload.get("scope_id"), str) and payload["scope_id"].strip()
        ):
            raise InvalidPayload("payload.scope_id is required for work-scoped sources")
        audience = payload.get("audience")
        if audience is not None and (
            not isinstance(audience, str) or not audience.strip() or len(audience) > 200
        ):
            raise InvalidPayload("payload.audience must be a non-empty string of at most 200 chars")
        if payload.get("effective_from") is not None:
            try:
                parse_time(payload["effective_from"])
            except ValueError as exc:
                raise InvalidPayload("payload.effective_from is not a valid timestamp") from exc
        if payload.get("authority_class") not in (
            "mandatory", "specification", "decision", "observation",
        ):
            raise InvalidPayload(
                "payload.authority_class must be one of mandatory/specification/decision/observation"
            )
        digest = payload.get("digest", "")
        if not (isinstance(digest, str) and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)):
            raise InvalidPayload("payload.digest must be 64 lowercase hex chars (sha256)")
        supersedes = payload.get("supersedes_revision", 0)
        if isinstance(supersedes, bool) or not isinstance(supersedes, int) or supersedes < 0:
            raise InvalidPayload("payload.supersedes_revision must be a non-negative integer")

    def record_context_link(self, actor, command_id, payload, now, reason=None):
        """Record a Contextist work link and deliver the pending op.

        Called by the context service after the protected adapter has
        initialized (or replayed) the Contextist work idempotently.
        """
        try:
            if not (isinstance(command_id, str) and command_id.strip()) or len(command_id) > 200:
                raise InvalidPayload("command_id must be a non-empty string of at most 200 chars")
            for field in ("request_id", "product_id", "contextist_work_id", "contextist_db_identity"):
                value = payload.get(field)
                if not (isinstance(value, str) and value.strip()):
                    raise InvalidPayload(f"payload.{field} must be a non-empty string")
            for field in ("head_revision", "head_generation"):
                value = payload.get(field)
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise InvalidPayload(f"payload.{field} must be a non-negative integer")
            authorize(actor, "initialize_context", payload["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = conn.execute(
                "SELECT payload_digest, outcome_sequence FROM idempotencies"
                " WHERE principal_id = ? AND command_id = ?",
                (actor.principal_id, command_id),
            ).fetchone()
            if seen is not None:
                if seen["payload_digest"] != digest:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        ChangedPayload(f"command {command_id} already used with a changed payload"),
                    )
                link = conn.execute(
                    "SELECT * FROM context_links WHERE request_id = ?",
                    (payload["request_id"],),
                ).fetchone()
                outcome = {
                    "request_id": payload["request_id"],
                    "contextist_work_id": link["contextist_work_id"],
                    "head_revision": link["head_revision"],
                    "head_generation": link["head_generation"],
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            existing = conn.execute(
                "SELECT * FROM context_links WHERE request_id = ?",
                (payload["request_id"],),
            ).fetchone()
            if existing is not None:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    RequestExists(
                        f"context link already exists for {payload['request_id']}",
                        current_version=existing["head_revision"],
                    ),
                )
            conn.execute(
                "INSERT INTO context_links (request_id, product_id, contextist_work_id,"
                " contextist_db_identity, head_revision, head_generation, initialized_by,"
                " grant_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    payload["request_id"], payload["product_id"],
                    payload["contextist_work_id"], payload["contextist_db_identity"],
                    payload["head_revision"], payload["head_generation"],
                    actor.principal_id, actor.grant_id, now_s,
                ),
            )
            self._fault_hook("after_link_insert")
            cursor = conn.execute(
                "INSERT INTO facts (request_id, kind, actor_id, actor_kind, grant_id,"
                " command_id, correlation_id, payload_digest, before_version, after_version,"
                " reason, created_at) VALUES (?, 'context_initialized', ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)",
                (
                    payload["request_id"], actor.principal_id, actor.kind,
                    actor.grant_id, command_id, command_id, digest,
                    payload["head_revision"], reason, now_s,
                ),
            )
            sequence = cursor.lastrowid
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    actor.principal_id, command_id, digest, payload["request_id"],
                    payload["head_revision"], sequence,
                ),
            )
            conn.execute(
                "UPDATE pending_operations SET status = 'delivered', delivered_at = ?"
                " WHERE request_id = ? AND operation_type = 'register_work_context'"
                " AND status = 'pending'",
                (now_s, payload["request_id"]),
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "request_id": payload["request_id"],
            "contextist_work_id": payload["contextist_work_id"],
            "head_revision": payload["head_revision"],
            "head_generation": payload["head_generation"],
            "sequence": sequence,
            "replayed": False,
        }

    def fetch_request_row(self, request_id):
        """Host-internal request lookup; callers authorize before use."""
        row = self._conn.execute(
            "SELECT * FROM requests WHERE request_id = ?", (request_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def list_current_sources(self, product_id, request_id):
        # Source identity is per (product, source): another product's
        # chain can neither supersede nor hide this product's sources.
        rows = self._conn.execute(
            "SELECT * FROM sources WHERE product_id = ?"
            " AND revision = (SELECT MAX(revision) FROM sources s2"
            "                 WHERE s2.product_id = sources.product_id"
            "                 AND s2.source_id = sources.source_id)"
            " ORDER BY source_id",
            (product_id,),
        ).fetchall()
        applicable = []
        for row in rows:
            entry = dict(row)
            if entry["scope_type"] == "work":
                if entry["scope_id"] != request_id:
                    continue
            elif entry["scope_id"] != product_id:
                continue
            applicable.append(entry)
        return applicable

    def list_source_history(self, source_id, product_id=None):
        if product_id is None:
            rows = self._conn.execute(
                "SELECT * FROM sources WHERE source_id = ? ORDER BY product_id, revision",
                (source_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM sources WHERE product_id = ? AND source_id = ?"
                " ORDER BY revision",
                (product_id, source_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def fetch_handoff_source(self, request_id, work_id):
        """Rows backing a handoff snapshot, or None if unresolved.

        Resolves the current plan revision for the request and
        its work item; returns None when either is missing so the
        builder fails closed on unresolved references.
        """
        conn = self._conn
        plan = conn.execute(
            "SELECT * FROM plans WHERE request_id = ?"
            " ORDER BY revision DESC LIMIT 1",
            (request_id,),
        ).fetchone()
        if plan is None:
            return None
        work = conn.execute(
            "SELECT * FROM work_items WHERE plan_id = ? AND work_id = ?",
            (plan["plan_id"], work_id),
        ).fetchone()
        if work is None:
            return None
        attempts = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM attempts WHERE plan_id = ? AND work_id = ?"
                " ORDER BY CAST(substr(attempt_id, 9) AS INTEGER)",
                (plan["plan_id"], work_id),
            ).fetchall()
        ]
        attempt_ids = [a["attempt_id"] for a in attempts]
        verifications = []
        acceptances = []
        observations = []
        if attempt_ids:
            marks = ", ".join("?" for _ in attempt_ids)
            verifications = [
                dict(r)
                for r in conn.execute(
                    f"SELECT * FROM verifications WHERE attempt_id IN ({marks})"
                    " ORDER BY CAST(substr(verification_id, 14) AS INTEGER)",
                    attempt_ids,
                ).fetchall()
            ]
            acceptances = [
                dict(r)
                for r in conn.execute(
                    f"SELECT * FROM acceptances WHERE attempt_id IN ({marks})"
                    " ORDER BY CAST(substr(acceptance_id, 12) AS INTEGER)",
                    attempt_ids,
                ).fetchall()
            ]
            observations = [
                dict(r)
                for r in conn.execute(
                    f"SELECT observation_id, attempt_id, role, evidence_source,"
                    f" started_at, ended_at FROM observations WHERE attempt_id IN ({marks})"
                    " ORDER BY CAST(substr(observation_id, 13) AS INTEGER)",
                    attempt_ids,
                ).fetchall()
            ]
        grants = [
            dict(r)
            for r in conn.execute(
                "SELECT grant_id, kind, subject_digest, work_id, approved_by,"
                " approver_kind, created_at FROM grants WHERE plan_id = ?"
                " AND kind != 'rejection'"
                " AND (work_id IS NULL OR work_id = ?)"
                " ORDER BY created_at, grant_id",
                (plan["plan_id"], work_id),
            ).fetchall()
        ]
        return {
            "plan": dict(plan),
            "work": dict(work),
            "grants": grants,
            "attempts": attempts,
            "verifications": verifications,
            "acceptances": acceptances,
            "observations": observations,
            "context_link": self.get_context_link(request_id),
            "sources": self.list_current_sources(plan["product_id"], request_id),
        }

    def create_handoff_snapshot(self, actor, content, digest, now):
        """Persist a snapshot by content digest (idempotent, scoped).

        The supplied digest must self-certify: it is recomputed
        from the canonical content here, so a tampered content or
        fabricated digest can never be stored.
        """
        try:
            authorize(actor, "read_request", None, now)
        except StoreError as exc:
            raise self._deny(actor, f"snapshot:{str(digest)[:16]}", now, exc) from exc
        recomputed = hashlib.sha256(
            json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        if recomputed != digest:
            raise self._deny(
                actor, f"snapshot:{str(digest)[:16]}", now,
                AdmissionDenied(
                    "snapshot digest does not match its content",
                    reason="snapshot_digest_mismatch",
                ),
            )
        product_id = content["work"]["product_id"]
        if product_id not in actor.products:
            raise self._deny(
                actor, f"snapshot:{digest[:16]}", now,
                NotFound(f"handoff snapshot snap-{digest[:16]} not found"),
            )
        snapshot_id = f"snap-{digest[:16]}"
        existing = self._conn.execute(
            "SELECT * FROM handoff_snapshots WHERE digest = ? AND product_id = ?",
            (digest, product_id),
        ).fetchone()
        if existing is not None:
            row = dict(existing)
            row["content"] = json.loads(row.pop("content_json"))
            return {**row, "replayed": True}
        try:
            self._conn.execute(
                "INSERT INTO handoff_snapshots (snapshot_id, digest, work_id, plan_id,"
                " request_id, product_id, content_json, created_by, grant_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    snapshot_id, digest, content["work"]["work_id"],
                    content["work"]["plan_id"], content["work"]["request_id"],
                    product_id,
                    json.dumps(content, sort_keys=True, separators=(",", ":")),
                    actor.principal_id, actor.grant_id, format_time(now),
                ),
            )
            self._conn.commit()
        except sqlite3.IntegrityError:
            # Concurrent identical build won the race; replay its row.
            # A digest owned by another product is uniform NotFound,
            # never the raw integrity error or the other row's content.
            existing = self._conn.execute(
                "SELECT * FROM handoff_snapshots WHERE digest = ? AND product_id = ?",
                (digest, product_id),
            ).fetchone()
            if existing is None:
                raise self._deny(
                    actor, f"snapshot:{digest[:16]}", now,
                    NotFound(f"handoff snapshot snap-{digest[:16]} not found"),
                ) from None
            row = dict(existing)
            row["content"] = json.loads(row.pop("content_json"))
            return {**row, "replayed": True}
        row = self.get_handoff_snapshot(actor, snapshot_id, now)
        return {**row, "replayed": False}

    def get_handoff_snapshot(self, actor, snapshot_id, now):
        try:
            authorize(actor, "read_request", None, now)
        except StoreError as exc:
            raise self._deny(actor, f"snapshot:{snapshot_id}", now, exc) from exc
        row = self._conn.execute(
            "SELECT * FROM handoff_snapshots WHERE snapshot_id = ?", (snapshot_id,)
        ).fetchone()
        if row is None or row["product_id"] not in actor.products:
            raise self._deny(
                actor, f"snapshot:{snapshot_id}", now,
                NotFound(f"handoff snapshot {snapshot_id} not found"),
            )
        result = dict(row)
        result["content"] = json.loads(row["content_json"])
        return result

    def latest_handoff_decision(self, actor, snapshot_id, now):
        try:
            authorize(actor, "read_request", None, now)
        except StoreError as exc:
            raise self._deny(actor, f"snapshot:{snapshot_id}", now, exc) from exc
        snapshot = self._conn.execute(
            "SELECT product_id FROM handoff_snapshots WHERE snapshot_id = ?",
            (snapshot_id,),
        ).fetchone()
        if snapshot is None or snapshot["product_id"] not in actor.products:
            return None
        row = self._conn.execute(
            "SELECT * FROM handoff_approvals WHERE snapshot_id = ?"
            " ORDER BY CAST(substr(approval_id, 18) AS INTEGER) DESC LIMIT 1",
            (snapshot_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def decide_handoff_snapshot(self, actor, command_id, payload, now, reason):
        """Record an owner approve/reject decision for one snapshot.

        Authority is the `approve_handoff` operation resolved from
        the protected principal mapping — never from payload text.
        The decision binds actor, work, recipient, digest, and an
        expected version (current decision count); stale previews
        and conflicting concurrent commands lose deterministically.
        Participants in the underlying work (snapshot creator,
        plan creator, attempt launchers/verifiers/acceptors) and
        the recipient themselves may not approve. Recording a
        decision grants no access by itself.
        """
        def _deny_now(exc):
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            return self._deny(actor, audit_id, now, exc)

        try:
            self._validate_command_id(command_id)
            if not isinstance(payload, dict):
                raise InvalidPayload("handoff decision payload must be an object")
            decision = payload.get("decision")
            if decision not in ("approved", "rejected", "evaluation_complete"):
                raise InvalidPayload(
                    "payload.decision must be approved, rejected, or evaluation_complete"
                )
            if not (isinstance(reason, str) and reason.strip() and len(reason) <= 2000):
                raise AdmissionDenied(
                    "handoff decision requires an auditable reason",
                    reason="handoff_reason_missing",
                )
            snapshot_id = payload.get("snapshot_id")
            if not (isinstance(snapshot_id, str) and snapshot_id.strip()):
                raise InvalidPayload("payload.snapshot_id is required")
            recipient_raw = payload.get("recipient_principal_id")
            recipient = recipient_raw.strip() if isinstance(recipient_raw, str) else None
            if (
                not recipient
                or len(recipient) > 256
                or any(ch.isspace() for ch in recipient)
            ):
                raise AdmissionDenied(
                    "handoff recipient must be a canonical principal id",
                    reason="handoff_recipient_missing",
                )
            expected_version = payload.get("expected_version")
            if not (
                isinstance(expected_version, int)
                and not isinstance(expected_version, bool)
                and expected_version >= 0
            ):
                raise InvalidPayload("payload.expected_version must be a non-negative integer")
            authorize(actor, "approve_handoff", None, now)
        except StoreError as exc:
            raise _deny_now(exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                approval_id = f"handoff-approval-{seen['outcome_sequence']}"
                row = conn.execute(
                    "SELECT * FROM handoff_approvals WHERE approval_id = ?",
                    (approval_id,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise _deny_now(
                        NotFound(f"handoff approval {approval_id} not found")
                    )
                conn.execute("COMMIT")
                return {**dict(row), "replayed": True}
            snapshot = conn.execute(
                "SELECT * FROM handoff_snapshots WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchone()
            if snapshot is None or snapshot["product_id"] not in actor.products:
                conn.execute("ROLLBACK")
                raise _deny_now(
                    NotFound(f"handoff snapshot {snapshot_id} not found")
                )
            try:
                authorize(actor, "approve_handoff", snapshot["product_id"], now)
            except StoreError as exc:
                conn.execute("ROLLBACK")
                raise _deny_now(exc) from exc
            if payload.get("digest") != snapshot["digest"]:
                conn.execute("ROLLBACK")
                raise _deny_now(
                    AdmissionDenied(
                        "handoff decision digest does not match the snapshot",
                        reason="handoff_digest_mismatch",
                    )
                )
            if recipient == actor.principal_id:
                conn.execute("ROLLBACK")
                raise _deny_now(
                    AdmissionDenied(
                        "the approver cannot approve a handoff to themselves",
                        reason="self_approval",
                    )
                )
            participants = {snapshot["created_by"]}
            plan_row = conn.execute(
                "SELECT created_by FROM plans WHERE plan_id = ?",
                (snapshot["plan_id"],),
            ).fetchone()
            if plan_row is not None:
                participants.add(plan_row["created_by"])
            for participant_row in conn.execute(
                "SELECT DISTINCT launched_by AS pid FROM attempts"
                " WHERE plan_id = ? AND work_id = ?"
                " UNION SELECT DISTINCT verified_by FROM verifications v"
                " JOIN attempts a ON a.attempt_id = v.attempt_id"
                " WHERE a.plan_id = ? AND a.work_id = ?"
                " UNION SELECT DISTINCT accepted_by FROM acceptances ac"
                " JOIN attempts a ON a.attempt_id = ac.attempt_id"
                " WHERE a.plan_id = ? AND a.work_id = ?",
                (
                    snapshot["plan_id"], snapshot["work_id"],
                    snapshot["plan_id"], snapshot["work_id"],
                    snapshot["plan_id"], snapshot["work_id"],
                ),
            ).fetchall():
                if participant_row["pid"]:
                    participants.add(participant_row["pid"])
            if actor.principal_id in participants:
                conn.execute("ROLLBACK")
                raise _deny_now(
                    AdmissionDenied(
                        "a participant in this work cannot approve its handoff",
                        reason="self_approval",
                    )
                )
            current_count = conn.execute(
                "SELECT COUNT(*) FROM handoff_approvals WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchone()[0]
            expected = payload.get("expected_version")
            if expected != current_count:
                conn.execute("ROLLBACK")
                raise _deny_now(
                    AdmissionDenied(
                        "handoff decision is based on a stale preview",
                        reason="stale_version",
                    )
                )
            sequence = self._next_fact_seq(conn)
            approval_id = f"handoff-approval-{sequence}"
            conn.execute(
                "INSERT INTO handoff_approvals (approval_id, snapshot_id, digest,"
                " work_id, plan_id, request_id, product_id, recipient_principal_id,"
                " decision, expected_version, approver_id, approver_kind, reason,"
                " grant_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    approval_id, snapshot_id, snapshot["digest"],
                    snapshot["work_id"], snapshot["plan_id"], snapshot["request_id"],
                    snapshot["product_id"], recipient, decision, expected,
                    actor.principal_id, actor.kind, reason, actor.grant_id, now_s,
                ),
            )
            kind = (
                "handoff_approved" if decision == "approved"
                else "handoff_rejected" if decision == "rejected"
                else "handoff_evaluation_completed"
            )
            fact_sequence = self._append_fact(
                conn, request_id=snapshot["request_id"],
                kind=kind,
                actor=actor, command_id=command_id, digest=digest, before=0, after=0,
                reason=reason, now_s=now_s, entity_id=approval_id,
            )
            if fact_sequence != sequence:
                raise StoreError("internal handoff sequence mismatch")
            self._ledger_insert(
                conn, actor, command_id, digest, snapshot["request_id"],
                expected + 1, sequence,
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
            return {
                "approval_id": approval_id,
                "snapshot_id": snapshot_id,
                "digest": snapshot["digest"],
                "decision": decision,
                "recipient_principal_id": recipient,
                "expected_version": expected,
                "approver_id": actor.principal_id,
                "replayed": False,
            }
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise

    # -- Handoff read grants (P12-U) ------------------------------------
    # A grant is scoped to (snapshot digest, product, work,
    # recipient) and parented on one specific approval row. It
    # expires at the earliest of its configured lifetime, explicit
    # revocation, supersession/rejection of the parent approval,
    # or completion of the underlying evaluation (an acceptance
    # for the work). There is no automatic renewal: regranting
    # after expiry/revocation requires a newer owner decision.

    def _handoff_participants(self, conn, snapshot):
        participants = {snapshot["created_by"]}
        plan_row = conn.execute(
            "SELECT created_by FROM plans WHERE plan_id = ?", (snapshot["plan_id"],)
        ).fetchone()
        if plan_row is not None:
            participants.add(plan_row["created_by"])
        for row in conn.execute(
            "SELECT DISTINCT launched_by AS pid FROM attempts"
            " WHERE plan_id = ? AND work_id = ?"
            " UNION SELECT DISTINCT verified_by FROM verifications v"
            " JOIN attempts a ON a.attempt_id = v.attempt_id"
            " WHERE a.plan_id = ? AND a.work_id = ?"
            " UNION SELECT DISTINCT accepted_by FROM acceptances ac"
            " JOIN attempts a ON a.attempt_id = ac.attempt_id"
            " WHERE a.plan_id = ? AND a.work_id = ?",
            (
                snapshot["plan_id"], snapshot["work_id"],
                snapshot["plan_id"], snapshot["work_id"],
                snapshot["plan_id"], snapshot["work_id"],
            ),
        ).fetchall():
            if row["pid"]:
                participants.add(row["pid"])
        return participants

    def issue_handoff_grant(self, actor, command_id, payload, now, reason=None, known_recipients=None):
        def _deny_now(exc):
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            return self._deny(actor, audit_id, now, exc)

        try:
            self._validate_command_id(command_id)
            self._validate_reason(reason)
            if not isinstance(payload, dict):
                raise InvalidPayload("grant payload must be an object")
            snapshot_id = payload.get("snapshot_id")
            recipient_raw = payload.get("recipient_principal_id")
            recipient = recipient_raw.strip() if isinstance(recipient_raw, str) else None
            if not (isinstance(snapshot_id, str) and snapshot_id.strip()):
                raise InvalidPayload("payload.snapshot_id is required")
            if not recipient or len(recipient) > 256 or any(c.isspace() for c in recipient):
                raise AdmissionDenied(
                    "handoff recipient must be a canonical principal id",
                    reason="handoff_recipient_missing",
                )
            if known_recipients is not None and recipient not in known_recipients:
                raise AdmissionDenied(
                    "handoff recipient is not a mapped principal",
                    reason="handoff_recipient_unknown",
                )
            try:
                expires_epoch = parse_time(payload.get("expires_at")).timestamp() if payload.get("expires_at") else None
                now_epoch = parse_time(now).timestamp()
            except (ValueError, TypeError, AttributeError):
                raise AdmissionDenied(
                    "handoff grant expiry is unparseable",
                    reason="handoff_expiry_invalid",
                ) from None
            if expires_epoch is None or expires_epoch <= now_epoch:
                raise AdmissionDenied(
                    "handoff grant expiry must be in the future",
                    reason="handoff_expiry_invalid",
                )
            # P12-RM11: protected maximum lifetime (synthetic 24h).
            # Overlong grants are rejected explicitly; effective
            # access is the earliest of max lifetime, requested
            # expiry, evaluation completion, revocation, and loss
            # of parent authority.
            max_lifetime_seconds = 24 * 60 * 60
            if expires_epoch > now_epoch + max_lifetime_seconds:
                raise AdmissionDenied(
                    "handoff grant expiry exceeds the protected 24h maximum lifetime",
                    reason="handoff_expiry_exceeds_max_lifetime",
                )
        except StoreError as exc:
            raise _deny_now(exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                grant_id = f"hgrant-{seen['outcome_sequence']}"
                row = conn.execute(
                    "SELECT * FROM handoff_grants WHERE grant_row_id = ?", (grant_id,)
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise _deny_now(NotFound(f"handoff grant {grant_id} not found"))
                conn.execute("COMMIT")
                return {**dict(row), "replayed": True}
            snapshot = conn.execute(
                "SELECT * FROM handoff_snapshots WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchone()
            if snapshot is None or snapshot["product_id"] not in actor.products:
                conn.execute("ROLLBACK")
                raise _deny_now(NotFound(f"handoff snapshot {snapshot_id} not found"))
            try:
                authorize(actor, "approve_handoff", snapshot["product_id"], now)
            except StoreError as exc:
                conn.execute("ROLLBACK")
                raise _deny_now(exc) from exc
            if payload.get("digest") != snapshot["digest"]:
                conn.execute("ROLLBACK")
                raise _deny_now(
                    AdmissionDenied(
                        "grant digest does not match the snapshot",
                        reason="handoff_digest_mismatch",
                    )
                )
            if actor.principal_id in self._handoff_participants(conn, snapshot) or recipient == actor.principal_id:
                conn.execute("ROLLBACK")
                raise _deny_now(
                    AdmissionDenied(
                        "a work participant cannot issue a handoff grant",
                        reason="self_approval",
                    )
                )
            latest = conn.execute(
                "SELECT * FROM handoff_approvals WHERE snapshot_id = ?"
                " ORDER BY CAST(substr(approval_id, 18) AS INTEGER) DESC LIMIT 1",
                (snapshot_id,),
            ).fetchone()
            if (
                latest is None
                or latest["decision"] != "approved"
                or latest["recipient_principal_id"] != recipient
                or latest["digest"] != snapshot["digest"]
            ):
                conn.execute("ROLLBACK")
                raise _deny_now(
                    AdmissionDenied(
                        "no current approved handoff decision for this recipient",
                        reason="handoff_not_approved",
                    )
                )
            active = conn.execute(
                "SELECT grant_row_id, approval_id FROM handoff_grants WHERE snapshot_id = ?"
                " AND recipient_principal_id = ? AND revoked_at IS NULL"
                " AND expires_at > ?"
                " ORDER BY CAST(substr(grant_row_id, 8) AS INTEGER) DESC LIMIT 1",
                (snapshot_id, recipient, now_s),
            ).fetchone()
            # A still-unexpired grant under a superseded approval is
            # already unusable (reads deny parent_authority_lost);
            # it does not block the replacement the newer approval
            # just authorized. Only a grant under the *current*
            # approval blocks duplicates.
            if active is not None and active["approval_id"] == latest["approval_id"]:
                conn.execute("ROLLBACK")
                raise _deny_now(
                    AdmissionDenied(
                        "an active handoff grant already exists for this recipient",
                        reason="handoff_grant_active",
                    )
                )
            prior = conn.execute(
                "SELECT approval_id FROM handoff_grants WHERE snapshot_id = ?"
                " AND recipient_principal_id = ?"
                " ORDER BY CAST(substr(grant_row_id, 8) AS INTEGER) DESC LIMIT 1",
                (snapshot_id, recipient),
            ).fetchone()
            if prior is not None and prior["approval_id"] == latest["approval_id"]:
                # Regrant after expiry/revocation needs a *newer*
                # owner decision than the one the dead grant used.
                conn.execute("ROLLBACK")
                raise _deny_now(
                    AdmissionDenied(
                        "regrant requires a fresh owner authorization",
                        reason="fresh_authorization_required",
                    )
                )
            sequence = self._next_fact_seq(conn)
            grant_row_id = f"hgrant-{sequence}"
            conn.execute(
                "INSERT INTO handoff_grants (grant_row_id, snapshot_id, digest,"
                " work_id, plan_id, request_id, product_id, recipient_principal_id,"
                " approval_id, issued_by, issuer_kind, expires_at, grant_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    grant_row_id, snapshot_id, snapshot["digest"],
                    snapshot["work_id"], snapshot["plan_id"], snapshot["request_id"],
                    snapshot["product_id"], recipient, latest["approval_id"],
                    actor.principal_id, actor.kind, format_time(payload["expires_at"]),
                    actor.grant_id, now_s,
                ),
            )
            fact_sequence = self._append_fact(
                conn, request_id=snapshot["request_id"], kind="handoff_grant_issued",
                actor=actor, command_id=command_id, digest=digest, before=0, after=0,
                reason=reason, now_s=now_s, entity_id=grant_row_id,
            )
            if fact_sequence != sequence:
                raise StoreError("internal handoff grant sequence mismatch")
            self._ledger_insert(
                conn, actor, command_id, digest, snapshot["request_id"], 1, sequence
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
            return {
                "grant_row_id": grant_row_id,
                "snapshot_id": snapshot_id,
                "digest": snapshot["digest"],
                "recipient_principal_id": recipient,
                "approval_id": latest["approval_id"],
                "expires_at": format_time(payload["expires_at"]),
                "replayed": False,
            }
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise

    def revoke_handoff_grant(self, actor, command_id, payload, now, reason=None):
        def _deny_now(exc):
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            return self._deny(actor, audit_id, now, exc)

        try:
            self._validate_command_id(command_id)
            if not isinstance(payload, dict):
                raise InvalidPayload("revoke payload must be an object")
            grant_row_id = payload.get("grant_row_id")
            if not (isinstance(grant_row_id, str) and grant_row_id.strip()):
                raise InvalidPayload("payload.grant_row_id is required")
            self._validate_reason(reason)
            if not (isinstance(reason, str) and reason.strip()):
                raise AdmissionDenied(
                    "revocation requires an auditable reason",
                    reason="handoff_reason_missing",
                )
        except StoreError as exc:
            raise _deny_now(exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                row = conn.execute(
                    "SELECT * FROM handoff_grants WHERE grant_row_id = ?",
                    (grant_row_id,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise _deny_now(NotFound(f"handoff grant {grant_row_id} not found"))
                conn.execute("COMMIT")
                return {**dict(row), "replayed": True}
            row = conn.execute(
                "SELECT * FROM handoff_grants WHERE grant_row_id = ?",
                (grant_row_id,),
            ).fetchone()
            if row is None or row["product_id"] not in actor.products:
                conn.execute("ROLLBACK")
                raise _deny_now(NotFound(f"handoff grant {grant_row_id} not found"))
            try:
                authorize(actor, "approve_handoff", row["product_id"], now)
            except StoreError as exc:
                conn.execute("ROLLBACK")
                raise _deny_now(exc) from exc
            if row["revoked_at"] is not None:
                # Already revoked: idempotent success, no new fact,
                # but the command id is still ledger-bound so reusing
                # it with a different payload raises ChangedPayload.
                original = conn.execute(
                    "SELECT rowid FROM facts WHERE kind = 'handoff_grant_revoked'"
                    " AND entity_id = ? ORDER BY rowid DESC LIMIT 1",
                    (grant_row_id,),
                ).fetchone()
                sequence = original[0] if original is not None else self._next_fact_seq(conn)
                self._ledger_insert(
                    conn, actor, command_id, digest, row["request_id"], 2, sequence
                )
                conn.execute("COMMIT")
                return {**dict(row), "replayed": True}
            conn.execute(
                "UPDATE handoff_grants SET revoked_at = ?, revoke_reason = ?"
                " WHERE grant_row_id = ?",
                (now_s, reason, grant_row_id),
            )
            sequence = self._next_fact_seq(conn)
            fact_sequence = self._append_fact(
                conn, request_id=row["request_id"], kind="handoff_grant_revoked",
                actor=actor, command_id=command_id, digest=digest, before=0, after=0,
                reason=reason, now_s=now_s, entity_id=grant_row_id,
            )
            if fact_sequence != sequence:
                raise StoreError("internal handoff revoke sequence mismatch")
            self._ledger_insert(
                conn, actor, command_id, digest, row["request_id"], 2, sequence
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
            updated = conn.execute(
                "SELECT * FROM handoff_grants WHERE grant_row_id = ?", (grant_row_id,)
            ).fetchone()
            return {**dict(updated), "replayed": False}
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise

    def read_handoff_snapshot_granted(self, actor, snapshot_id, now, offset=0, limit=None):
        """Authorized snapshot read for the grant recipient only.

        Every call revalidates the actor's own grant status, the
        grant row (recipient, digest, expiry, revocation), the
        parent approval (still the latest decision), and that the
        underlying evaluation has not completed (no acceptance
        for the snapshot's attempts yet). Allowed reads append a
        minimal-metadata fact; denied reads are audit-only. No
        snapshot content is returned on denial, and foreign
        snapshots are indistinguishable from missing ones.
        """
        def _deny_now(exc):
            return self._deny(actor, f"handoff-read:{snapshot_id}", now, exc)

        try:
            now_epoch = parse_time(now).timestamp()
        except (ValueError, TypeError, AttributeError):
            # The audit/authorize paths themselves parse `now`, so
            # an unparseable clock cannot be audit-denied; surface
            # the payload error directly instead of a ValueError.
            raise InvalidPayload("now is unparseable") from None
        try:
            authorize(actor, "read_request", None, now)
        except StoreError as exc:
            raise _deny_now(exc) from exc
        if not (isinstance(offset, int) and not isinstance(offset, bool) and offset >= 0):
            raise _deny_now(InvalidPayload("offset must be a non-negative integer"))
        if limit is not None and not (
            isinstance(limit, int) and not isinstance(limit, bool) and limit > 0
        ):
            raise _deny_now(InvalidPayload("limit must be a positive integer"))
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            snapshot = conn.execute(
                "SELECT * FROM handoff_snapshots WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchone()
            def _refuse(reason):
                conn.execute("ROLLBACK")
                raise _deny_now(
                    AdmissionDenied("handoff access denied", reason=reason)
                )

            if snapshot is None or snapshot["product_id"] not in actor.products:
                _refuse("handoff_access_denied")
            grant = conn.execute(
                "SELECT * FROM handoff_grants WHERE snapshot_id = ?"
                " AND recipient_principal_id = ?"
                " ORDER BY CAST(substr(grant_row_id, 8) AS INTEGER) DESC LIMIT 1",
                (snapshot_id, actor.principal_id),
            ).fetchone()
            if grant is None:
                _refuse("handoff_access_denied")
            if grant["revoked_at"] is not None:
                _refuse("grant_revoked")
            max_lifetime_seconds = 24 * 60 * 60
            created_epoch = parse_time(grant["created_at"]).timestamp()
            expires_epoch = parse_time(grant["expires_at"]).timestamp()
            effective_expiry = min(expires_epoch, created_epoch + max_lifetime_seconds)
            if now_epoch >= effective_expiry:
                _refuse("grant_expired")
            latest = conn.execute(
                "SELECT * FROM handoff_approvals WHERE snapshot_id = ?"
                " ORDER BY CAST(substr(approval_id, 18) AS INTEGER) DESC LIMIT 1",
                (snapshot_id,),
            ).fetchone()
            # P12-RM11: evaluation completion is a separate owner
            # decision for the named reader and exact snapshot. It
            # ends read access independently of artifact acceptance
            # and implementation grant expiry.
            if (
                latest is not None
                and latest["decision"] == "evaluation_complete"
                and latest["recipient_principal_id"] == actor.principal_id
                and latest["digest"] == snapshot["digest"]
            ):
                _refuse("evaluation_complete")
            if (
                latest is None
                or latest["approval_id"] != grant["approval_id"]
                or latest["decision"] != "approved"
                or latest["recipient_principal_id"] != actor.principal_id
                or latest["digest"] != snapshot["digest"]
                or grant["digest"] != snapshot["digest"]
            ):
                _refuse("parent_authority_lost")
            content = json.loads(snapshot["content_json"])
            total = len(content["execution"])
            if limit is not None:
                page = content["execution"][offset:offset + limit]
            else:
                page = content["execution"][offset:]
            content = {**content, "execution": page}
            self._append_fact(
                conn, request_id=snapshot["request_id"], kind="handoff_access_granted",
                actor=actor, command_id=f"handoff-read:{snapshot_id}",
                digest=payload_digest({"snapshot_id": snapshot_id, "recipient": actor.principal_id}, 0),
                before=0, after=0, reason=None, now_s=format_time(now),
                entity_id=grant["grant_row_id"],
            )
            conn.execute("COMMIT")
            return {
                "snapshot_id": snapshot_id,
                "digest": snapshot["digest"],
                "content": content,
                "grant_row_id": grant["grant_row_id"],
                "page": {"offset": offset, "limit": limit, "total": total},
            }
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise

    def get_context_link(self, request_id):
        row = self._conn.execute(
            "SELECT * FROM context_links WHERE request_id = ?", (request_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    # -- conversation and proposals (P03) --------------------------------------

    def _command_replay(self, conn, actor, command_id, digest, now):
        seen = conn.execute(
            "SELECT payload_digest, request_id, outcome_version, outcome_sequence"
            " FROM idempotencies WHERE principal_id = ? AND command_id = ?",
            (actor.principal_id, command_id),
        ).fetchone()
        if seen is None:
            return None
        if seen["payload_digest"] != digest:
            conn.execute("ROLLBACK")
            raise self._deny(
                actor, command_id, now,
                ChangedPayload(f"command {command_id} already used with a changed payload"),
            )
        return seen

    def _request_in_scope(self, conn, actor, command_id, request_id, product_id, now):
        row = conn.execute(
            "SELECT product_id, version FROM requests WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if row is None or row["product_id"] != product_id or product_id not in actor.products:
            conn.execute("ROLLBACK")
            raise self._deny(
                actor, command_id, now, NotFound(f"request {request_id} not found")
            )
        return row

    def post_message(self, actor, command_id, payload, now, reason=None):
        """Append one conversation message; never changes request state."""
        try:
            if not isinstance(payload, dict):
                raise InvalidPayload("payload must be an object")
            if not (isinstance(command_id, str) and command_id.strip()) or len(command_id) > 200:
                raise InvalidPayload("command_id must be a non-empty string of at most 200 chars")
            for field in ("request_id", "product_id", "body"):
                value = payload.get(field)
                if not (isinstance(value, str) and value.strip()):
                    raise InvalidPayload(f"payload.{field} must be a non-empty string")
            if len(payload["body"]) > 2000:
                raise InvalidPayload("payload.body exceeds 2000 characters")
            unknown = set(payload) - {"request_id", "product_id", "body", "proposal_id"}
            if unknown:
                raise InvalidPayload(f"unknown payload fields: {sorted(unknown)}")
            if reason is not None and (not isinstance(reason, str) or len(reason) > 200):
                raise InvalidPayload("reason must be a string of at most 200 characters")
            authorize(actor, "post_message", payload["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                outcome = {
                    "message_id": f"message-{seen['outcome_sequence']}",
                    "request_id": payload["request_id"],
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            row = self._request_in_scope(
                conn, actor, command_id, payload["request_id"], payload["product_id"], now
            )
            proposal_id = payload.get("proposal_id")
            if proposal_id is not None:
                found = conn.execute(
                    "SELECT proposal_id FROM proposals WHERE proposal_id = ? AND request_id = ?",
                    (proposal_id, payload["request_id"]),
                ).fetchone()
                if found is None:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now, NotFound(f"proposal {proposal_id} not found")
                    )
            cursor = conn.execute(
                "INSERT INTO facts (request_id, kind, actor_id, actor_kind, grant_id,"
                " command_id, correlation_id, payload_digest, before_version, after_version,"
                " reason, created_at) VALUES (?, 'conversation_message', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    payload["request_id"], actor.principal_id, actor.kind,
                    actor.grant_id, command_id, command_id, digest,
                    row["version"], row["version"], reason, now_s,
                ),
            )
            sequence = cursor.lastrowid
            message_id = f"message-{sequence}"
            conn.execute(
                "INSERT INTO messages (message_id, request_id, product_id, actor_id,"
                " actor_kind, body, proposal_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    message_id, payload["request_id"], payload["product_id"],
                    actor.principal_id, actor.kind, payload["body"], proposal_id, now_s,
                ),
            )
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, ?, ?)",
                (actor.principal_id, command_id, digest, payload["request_id"], row["version"], sequence),
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "message_id": message_id,
            "request_id": payload["request_id"],
            "sequence": sequence,
            "replayed": False,
        }

    def record_proposal(self, actor, command_id, payload, now, reason=None):
        """Store one validated reasoning proposal; request state is unchanged."""
        try:
            if not isinstance(payload, dict):
                raise InvalidPayload("payload must be an object")
            if not (isinstance(command_id, str) and command_id.strip()) or len(command_id) > 200:
                raise InvalidPayload("command_id must be a non-empty string of at most 200 chars")
            for field in ("request_id", "product_id", "participant_id", "bundle_digest"):
                value = payload.get(field)
                if not (isinstance(value, str) and value.strip()):
                    raise InvalidPayload(f"payload.{field} must be a non-empty string")
            if payload.get("proposal_id") is not None and not (
                isinstance(payload["proposal_id"], str) and payload["proposal_id"].strip()
            ):
                raise InvalidPayload("payload.proposal_id must be a non-empty string when supplied")
            if not isinstance(payload.get("proposal"), dict):
                raise InvalidPayload("payload.proposal must be an object")
            if not isinstance(payload.get("evidence_snapshot"), list):
                raise InvalidPayload("payload.evidence_snapshot must be a list")
            if not (
                isinstance(payload.get("question"), str) and payload["question"].strip()
            ) or len(payload.get("question") or "") > 2000:
                raise InvalidPayload("payload.question must be a non-empty string of at most 2000 chars")
            for field in ("omissions", "blockers"):
                if field in payload and not isinstance(payload[field], list):
                    raise InvalidPayload(f"payload.{field} must be a list")
            if reason is not None and (not isinstance(reason, str) or len(reason) > 200):
                raise InvalidPayload("reason must be a string of at most 200 characters")
            authorize(actor, "analyze", payload["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                outcome = {
                    "proposal_id": f"proposal-{seen['outcome_sequence']}",
                    "request_id": payload["request_id"],
                    "state": "proposed",
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            row = self._request_in_scope(
                conn, actor, command_id, payload["request_id"], payload["product_id"], now
            )
            cursor = conn.execute(
                "INSERT INTO facts (request_id, kind, actor_id, actor_kind, grant_id,"
                " command_id, correlation_id, payload_digest, before_version, after_version,"
                " reason, created_at) VALUES (?, 'proposal_recorded', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    payload["request_id"], actor.principal_id, actor.kind,
                    actor.grant_id, command_id, command_id, digest,
                    row["version"], row["version"], reason, now_s,
                ),
            )
            sequence = cursor.lastrowid
            proposal_id = f"proposal-{sequence}"
            if payload.get("proposal_id") is not None and payload["proposal_id"] != proposal_id:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    InvalidPayload(
                        f"proposal_id must be {proposal_id} for this command sequence"
                    ),
                )
            conn.execute(
                "INSERT INTO proposals (proposal_id, request_id, product_id, participant_id,"
                " state, question, bundle_digest, omissions_json, blockers_json,"
                " payload_json, evidence_json, created_by, grant_id, created_at)"
                " VALUES (?, ?, ?, ?, 'proposed', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    proposal_id, payload["request_id"], payload["product_id"],
                    payload["participant_id"], payload["question"],
                    payload["bundle_digest"],
                    json.dumps(payload.get("omissions", []), sort_keys=True),
                    json.dumps(payload.get("blockers", []), sort_keys=True),
                    json.dumps(payload["proposal"], sort_keys=True),
                    json.dumps(payload["evidence_snapshot"], sort_keys=True),
                    actor.principal_id, actor.grant_id, now_s,
                ),
            )
            conn.execute(
                "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
                " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, ?, ?)",
                (actor.principal_id, command_id, digest, payload["request_id"], row["version"], sequence),
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "proposal_id": proposal_id,
            "request_id": payload["request_id"],
            "state": "proposed",
            "sequence": sequence,
            "replayed": False,
        }

    def get_proposal(self, actor, proposal_id, now):
        try:
            authorize(actor, "read_request", None, now)
        except StoreError as exc:
            raise self._deny(actor, f"proposal:{proposal_id}", now, exc) from exc
        row = self._conn.execute(
            "SELECT * FROM proposals WHERE proposal_id = ?", (proposal_id,)
        ).fetchone()
        if row is None or row["product_id"] not in actor.products:
            raise self._deny(
                actor, f"proposal:{proposal_id}", now,
                NotFound(f"proposal {proposal_id} not found"),
            )
        return {
            "proposal_id": row["proposal_id"],
            "request_id": row["request_id"],
            "product_id": row["product_id"],
            "participant_id": row["participant_id"],
            "state": row["state"],
            "question": row["question"],
            "bundle_digest": row["bundle_digest"],
            "omissions": json.loads(row["omissions_json"]),
            "blockers": json.loads(row["blockers_json"]),
            "proposal": json.loads(row["payload_json"]),
            "evidence_snapshot": json.loads(row["evidence_json"]),
            "created_by": row["created_by"],
            "created_at": row["created_at"],
        }

    def find_command_outcome(self, actor, command_id):
        """Look up a prior command outcome for ledger-first replay checks."""
        row = self._conn.execute(
            "SELECT * FROM idempotencies WHERE principal_id = ? AND command_id = ?",
            (actor.principal_id, command_id),
        ).fetchone()
        return dict(row) if row is not None else None

    def list_proposals(self, actor, request_id, now):
        self.get_request(actor, request_id, now)
        rows = self._conn.execute(
            "SELECT proposal_id FROM proposals WHERE request_id = ?"
            " ORDER BY CAST(substr(proposal_id, 10) AS INTEGER)",
            (request_id,),
        ).fetchall()
        return [self.get_proposal(actor, row["proposal_id"], now) for row in rows]

    def list_messages(self, actor, request_id, now):
        self.get_request(actor, request_id, now)
        rows = self._conn.execute(
            "SELECT * FROM messages WHERE request_id = ?"
            " ORDER BY CAST(substr(message_id, 9) AS INTEGER)",
            (request_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    # -- versioned plans, grants, dependent work (P04) --------------------------

    @staticmethod
    def _validate_reason(reason):
        if reason is not None and (not isinstance(reason, str) or len(reason) > 200):
            raise InvalidPayload("reason must be a string of at most 200 characters")

    @staticmethod
    def _is_digest(value):
        return (
            isinstance(value, str)
            and len(value) == 64
            and all(c in "0123456789abcdef" for c in value)
        )

    def _append_fact(self, conn, *, request_id, kind, actor, command_id, digest,
                     before, after, reason, now_s, entity_id=None):
        cursor = conn.execute(
            "INSERT INTO facts (request_id, kind, actor_id, actor_kind, grant_id,"
            " command_id, correlation_id, payload_digest, before_version, after_version,"
            " reason, entity_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                request_id, kind, actor.principal_id, actor.kind, actor.grant_id,
                command_id, command_id, digest, before, after, reason, entity_id, now_s,
            ),
        )
        return cursor.lastrowid

    def _ledger_insert(self, conn, actor, command_id, digest, request_id, outcome_version, sequence):
        conn.execute(
            "INSERT INTO idempotencies (principal_id, command_id, payload_digest,"
            " request_id, outcome_version, outcome_sequence) VALUES (?, ?, ?, ?, ?, ?)",
            (actor.principal_id, command_id, digest, request_id, outcome_version, sequence),
        )

    def _validate_command_id(self, command_id):
        if not (isinstance(command_id, str) and command_id.strip()) or len(command_id) > 200:
            raise InvalidPayload("command_id must be a non-empty string of at most 200 chars")

    @staticmethod
    def _validate_work_items(items):
        if not isinstance(items, list) or not items:
            raise InvalidPayload("work_items must be a non-empty list")
        seen = {}
        for item in items:
            if not isinstance(item, dict):
                raise InvalidPayload("work_items entries must be objects")
            work_id = item.get("work_id")
            title = item.get("title")
            depends = item.get("depends_on", [])
            if not (isinstance(work_id, str) and work_id.strip()) or len(work_id) > 200:
                raise InvalidPayload("work_items.work_id must be a non-empty string")
            if work_id in seen:
                raise InvalidPayload(f"duplicate work_id {work_id!r}")
            if not (isinstance(title, str) and title.strip()):
                raise InvalidPayload(f"work_items[{work_id}].title is required")
            if not isinstance(depends, list) or not all(isinstance(d, str) for d in depends):
                raise InvalidPayload(f"work_items[{work_id}].depends_on must be a list of strings")
            seen[work_id] = list(dict.fromkeys(depends))
        for work_id, depends in seen.items():
            for dep in depends:
                if dep == work_id:
                    raise InvalidPayload(f"work item {work_id!r} depends on itself (cycle)")
                if dep not in seen:
                    raise InvalidPayload(f"work item {work_id!r} depends on unknown {dep!r}")
        # Cycle detection (Kahn topological elimination, iterative).
        remaining = {work_id: set(deps) for work_id, deps in seen.items()}
        progressed = True
        while remaining and progressed:
            progressed = False
            for work_id in list(remaining):
                if remaining[work_id] <= set(seen) - set(remaining):
                    del remaining[work_id]
                    progressed = True
        if remaining:
            raise InvalidPayload("work_items contain a dependency cycle")
        return [
            {"work_id": w, "title": seen_title, "depends_on": seen[w]}
            for w, seen_title in (
                (item["work_id"], item["title"]) for item in items
            )
        ]

    def _plan_allowance_fields(self, payload):
        policy_json = payload.get("allowance_policy_json")
        policy_digest = payload.get("allowance_policy_digest")
        exempt = payload.get("allowance_exempt", 0)
        if not isinstance(exempt, (bool, int)) or exempt not in (0, 1):
            raise InvalidPayload("payload.allowance_exempt must be 0 or 1")
        if policy_json is not None:
            if not isinstance(policy_json, str):
                raise InvalidPayload("payload.allowance_policy_json must be a string")
            try:
                parsed_policy = json.loads(policy_json)
            except ValueError:
                raise InvalidPayload("payload.allowance_policy_json must be valid JSON") from None
            if not isinstance(parsed_policy, dict):
                raise InvalidPayload("payload.allowance_policy_json must encode an object")
            if not self._is_digest(policy_digest):
                raise InvalidPayload(
                    "payload.allowance_policy_digest must be 64 lowercase hex chars"
                )
        elif policy_digest is not None:
            raise InvalidPayload("payload.allowance_policy_digest requires a policy")
        if exempt and policy_json is not None:
            raise InvalidPayload("allowance policy and exemption are mutually exclusive")
        return policy_json, policy_digest, 1 if exempt else 0

    def _plan_route_fields(self, payload):
        authority_json = payload.get("route_authority_json")
        authority_digest_value = payload.get("route_authority_digest")
        if authority_json is not None:
            if not isinstance(authority_json, str):
                raise InvalidPayload("payload.route_authority_json must be a string")
            try:
                parsed_authority = json.loads(authority_json)
            except ValueError:
                raise InvalidPayload("payload.route_authority_json must be valid JSON") from None
            if not isinstance(parsed_authority, dict):
                raise InvalidPayload("payload.route_authority_json must encode an object")
            if not self._is_digest(authority_digest_value):
                raise InvalidPayload(
                    "payload.route_authority_digest must be 64 lowercase hex chars"
                )
            validate_route_authority(parsed_authority)
        elif authority_digest_value is not None:
            raise InvalidPayload("payload.route_authority_digest requires an authority")
        return authority_json, authority_digest_value

    def _plan_digests(self, payload):
        digests = {}
        for field in (
            "requirements_digest", "criteria_digest", "target_digest",
            "budget_digest", "plan_digest",
        ):
            value = payload.get(field)
            if not self._is_digest(value):
                raise InvalidPayload(f"payload.{field} must be 64 lowercase hex chars")
            digests[field] = value
        route_omitted = (
            "route_authority_json" not in payload
            and "route_authority_digest" not in payload
        )
        omitted = (
            "allowance_policy_json" not in payload
            and "allowance_policy_digest" not in payload
            and "allowance_exempt" not in payload
        )
        if omitted:
            digests["allowance_policy_json"] = None
            digests["allowance_policy_digest"] = None
            digests["allowance_exempt"] = 0
        else:
            policy_json, policy_digest, exempt = self._plan_allowance_fields(payload)
            digests["allowance_policy_json"] = policy_json
            digests["allowance_policy_digest"] = policy_digest
            digests["allowance_exempt"] = exempt
        digests["allowance_omitted"] = omitted
        if route_omitted:
            digests["route_authority_json"] = None
            digests["route_authority_digest"] = None
        else:
            authority_json, authority_digest_value = self._plan_route_fields(payload)
            digests["route_authority_json"] = authority_json
            digests["route_authority_digest"] = authority_digest_value
        digests["route_omitted"] = route_omitted
        return digests

    def create_plan(self, actor, command_id, payload, now, reason=None):
        """Create the next immutable plan revision for a request."""
        try:
            self._validate_command_id(command_id)
            if not isinstance(payload, dict):
                raise InvalidPayload("payload must be an object")
            mode = payload.get("mode")
            if mode not in ("advisory", "supervised"):
                raise UnsupportedMode(f"unsupported plan mode {mode!r}")
            for field in ("request_id", "product_id"):
                if not (isinstance(payload.get(field), str) and payload[field].strip()):
                    raise InvalidPayload(f"payload.{field} must be a non-empty string")
            self._validate_reason(reason)
            digests = self._plan_digests(payload)
            # P12-RM01-F (persistence boundary): creation requires resolved
            # explicit authorization; omitted/partial terms failing closed
            # here also cover direct store callers bypassing ApprovalService.
            if digests["allowance_policy_json"] is None and not digests["allowance_exempt"]:
                raise InvalidPayload(
                    "plan creation requires an approved allowance policy or explicit exemption"
                )
            work_items = self._validate_work_items(payload.get("work_items"))
            authorize(actor, "create_plan", payload.get("product_id"), now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                revision = seen["outcome_version"]
                outcome = {
                    "plan_id": f"{payload['request_id']}-plan-r{revision}",
                    "request_id": payload["request_id"],
                    "revision": revision,
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            self._request_in_scope(
                conn, actor, command_id, payload["request_id"], payload["product_id"], now
            )
            current_max = conn.execute(
                "SELECT COALESCE(MAX(revision), 0) AS rev FROM plans WHERE request_id = ?",
                (payload["request_id"],),
            ).fetchone()["rev"]
            if current_max > 0:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    StaleVersion(
                        "plan already exists; use amend_plan for the next revision",
                        current_version=current_max,
                    ),
                )
            revision = current_max + 1
            plan_id = f"{payload['request_id']}-plan-r{revision}"
            conn.execute(
                "INSERT INTO plans (plan_id, request_id, product_id, revision, mode,"
                " requirements_digest, criteria_digest, target_digest, budget_digest,"
                " plan_digest, allowance_policy_json, allowance_policy_digest,"
                " allowance_exempt, route_authority_json, route_authority_digest,"
                " created_by, creator_grant_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    plan_id, payload["request_id"], payload["product_id"], revision,
                    payload["mode"], digests["requirements_digest"],
                    digests["criteria_digest"], digests["target_digest"],
                    digests["budget_digest"], digests["plan_digest"],
                    digests["allowance_policy_json"], digests["allowance_policy_digest"],
                    digests["allowance_exempt"],
                    digests.get("route_authority_json"),
                    digests.get("route_authority_digest"),
                    actor.principal_id, actor.grant_id, now_s,
                ),
            )
            for item in work_items:
                conn.execute(
                    "INSERT INTO work_items (work_id, plan_id, request_id, product_id,"
                    " title, depends_on_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        item["work_id"], plan_id, payload["request_id"],
                        payload["product_id"], item["title"],
                        json.dumps(item["depends_on"]), now_s,
                    ),
                )
            sequence = self._append_fact(
                conn, request_id=payload["request_id"], kind="plan_created",
                actor=actor, command_id=command_id, digest=digest,
                before=current_max, after=revision, reason=reason,
                now_s=now_s, entity_id=plan_id,
            )
            self._ledger_insert(
                conn, actor, command_id, digest, payload["request_id"], revision, sequence
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "plan_id": plan_id,
            "request_id": payload["request_id"],
            "revision": revision,
            "sequence": sequence,
            "replayed": False,
        }

    def _plan_row(self, conn, plan_id):
        return conn.execute(
            "SELECT * FROM plans WHERE plan_id = ?", (plan_id,)
        ).fetchone()

    def _plan_rejected(self, conn, plan_id):
        return conn.execute(
            "SELECT 1 FROM grants WHERE plan_id = ? AND kind = 'rejection'", (plan_id,)
        ).fetchone() is not None

    def _current_revision(self, conn, request_id):
        row = conn.execute(
            "SELECT COALESCE(MAX(revision), 0) AS rev FROM plans WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        return row["rev"]

    def _find_grant(self, conn, plan_id, kind, subject_digest=None, work_id=None):
        query = "SELECT * FROM grants WHERE plan_id = ? AND kind = ?"
        params = [plan_id, kind]
        if subject_digest is not None:
            query += " AND subject_digest = ?"
            params.append(subject_digest)
        if work_id is not None:
            query += " AND work_id = ?"
            params.append(work_id)
        return conn.execute(
            query + " ORDER BY CAST(substr(grant_id, 7) AS INTEGER) LIMIT 1", params
        ).fetchone()

    @staticmethod
    def _pass_entity(plan_id, work_id):
        return json.dumps([plan_id, work_id], separators=(",", ":"))

    def _work_passed(self, conn, plan_id, work_id):
        return conn.execute(
            "SELECT sequence FROM facts WHERE kind = 'work_passed' AND entity_id = ?"
            " ORDER BY sequence LIMIT 1",
            (self._pass_entity(plan_id, work_id),),
        ).fetchone()

    def _deps_unmet(self, conn, plan_id, work_id):
        row = conn.execute(
            "SELECT depends_on_json FROM work_items WHERE plan_id = ? AND work_id = ?",
            (plan_id, work_id),
        ).fetchone()
        if row is None:
            return [work_id]
        return [
            d for d in json.loads(row["depends_on_json"])
            if not self._work_passed(conn, plan_id, d)
        ]

    def _insert_plan_revision(self, conn, actor, command_id, request_id, product_id,
                              mode, digests, work_items, now_s, reason, fact_kind):
        current_max = conn.execute(
            "SELECT COALESCE(MAX(revision), 0) AS rev FROM plans WHERE request_id = ?",
            (request_id,),
        ).fetchone()["rev"]
        revision = current_max + 1
        plan_id = f"{request_id}-plan-r{revision}"
        conn.execute(
            "INSERT INTO plans (plan_id, request_id, product_id, revision, mode,"
            " requirements_digest, criteria_digest, target_digest, budget_digest,"
            " plan_digest, allowance_policy_json, allowance_policy_digest,"
            " allowance_exempt, route_authority_json, route_authority_digest,"
            " created_by, creator_grant_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                plan_id, request_id, product_id, revision, mode,
                digests["requirements_digest"], digests["criteria_digest"],
                digests["target_digest"], digests["budget_digest"],
                digests["plan_digest"],
                digests.get("allowance_policy_json"), digests.get("allowance_policy_digest"),
                digests.get("allowance_exempt", 0),
                digests.get("route_authority_json"),
                digests.get("route_authority_digest"),
                actor.principal_id, actor.grant_id, now_s,
            ),
        )
        for item in work_items:
            conn.execute(
                "INSERT INTO work_items (work_id, plan_id, request_id, product_id,"
                " title, depends_on_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    item["work_id"], plan_id, request_id, product_id,
                    item["title"], json.dumps(item["depends_on"]), now_s,
                ),
            )
        sequence = self._append_fact(
            conn, request_id=request_id, kind=fact_kind, actor=actor,
            command_id=command_id, digest=payload_digest(
                {"plan_id": plan_id, "work_items": work_items, **digests}, revision
            ),
            before=current_max, after=revision, reason=reason,
            now_s=now_s, entity_id=plan_id,
        )
        return plan_id, revision, sequence

    def _decide(self, actor, command_id, payload, now, operation, kind, reason=None):
        """Shared flow for requirement/plan/run approvals and rejection."""
        plan_id = payload.get("plan_id") if isinstance(payload, dict) else None
        work_id = payload.get("work_id") if isinstance(payload, dict) else None
        plan = self._plan_row(self._conn, plan_id) if isinstance(plan_id, str) else None
        try:
            self._validate_command_id(command_id)
            if not isinstance(payload, dict) or not (
                isinstance(plan_id, str) and plan_id.strip()
            ):
                raise InvalidPayload("payload.plan_id must be a non-empty string")
            if kind == "run" and not (isinstance(work_id, str) and work_id.strip()):
                raise InvalidPayload("payload.work_id is required for run approval")
            if plan is None or plan["product_id"] not in actor.products:
                raise NotFound(f"plan {plan_id} not found")
            self._validate_reason(reason)
            authorize(actor, operation, plan["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest({**payload, "kind": kind}, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                fact = conn.execute(
                    "SELECT entity_id FROM facts WHERE sequence = ?",
                    (seen["outcome_sequence"],),
                ).fetchone()
                grant = None
                if fact is not None and fact["entity_id"]:
                    grant = conn.execute(
                        "SELECT * FROM grants WHERE grant_id = ?", (fact["entity_id"],)
                    ).fetchone()
                plan_now = self._plan_row(conn, plan_id)
                outcome = {
                    "grant_id": grant["grant_id"] if grant else None,
                    "plan_id": plan_id,
                    "kind": kind,
                    "subject_digest": grant["subject_digest"] if grant else None,
                    "plan_status": (
                        self._plan_status(conn, plan_now) if plan_now else None
                    ),
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            plan = self._plan_row(conn, plan_id)
            current = self._current_revision(conn, plan["request_id"])
            if plan["revision"] != current:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    StaleVersion(
                        f"plan {plan_id} is superseded by revision {current}",
                        current_version=current,
                    ),
                )
            rejected = self._plan_rejected(conn, plan_id)
            if rejected and kind != "rejection":
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now, PlanRejected(f"plan {plan_id} was rejected")
                )
            if plan["mode"] == "advisory" and kind != "rejection":
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    AdvisoryMode("advisory plans cannot be approved or executed"),
                )
            if kind in ("requirement", "plan", "run") and plan["created_by"] == actor.principal_id:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    SelfReview("the plan creator cannot approve their own plan"),
                )
            if kind == "requirement":
                subject = plan["requirements_digest"]
            elif kind == "plan":
                subject = plan["plan_digest"]
                if self._find_grant(conn, plan_id, "requirement", plan["requirements_digest"]) is None:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        PrerequisiteMissing(
                            "requirement approval is missing",
                            missing="requirement_approval",
                        ),
                    )
            elif kind == "run":
                subject = payload_digest(
                    {
                        "plan_digest": plan["plan_digest"],
                        "criteria_digest": plan["criteria_digest"],
                        "target_digest": plan["target_digest"],
                        "budget_digest": plan["budget_digest"],
                        "work_id": work_id,
                    },
                    0,
                )
                work = conn.execute(
                    "SELECT work_id FROM work_items WHERE plan_id = ? AND work_id = ?",
                    (plan_id, work_id),
                ).fetchone()
                if work is None:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now, NotFound(f"work item {work_id} not found")
                    )
                if self._find_grant(conn, plan_id, "requirement", plan["requirements_digest"]) is None:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        PrerequisiteMissing(
                            "requirement approval is missing",
                            missing="requirement_approval",
                        ),
                    )
                if self._find_grant(conn, plan_id, "plan", plan["plan_digest"]) is None:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        PrerequisiteMissing(
                            "plan approval is missing", missing="plan_approval"
                        ),
                    )
                unmet = self._deps_unmet(conn, plan_id, work_id)
                if unmet:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        DependenciesUnmet(
                            f"work {work_id} is blocked by unmet dependencies {unmet}",
                            unmet=unmet,
                        ),
                    )
            else:  # rejection
                subject = plan["plan_digest"]

            existing_grant = self._find_grant(
                conn, plan_id, kind, subject,
                work_id=work_id if kind == "run" else None,
            )
            if existing_grant is not None:
                outcome = {
                    "grant_id": existing_grant["grant_id"],
                    "plan_id": plan_id,
                    "kind": kind,
                    "subject_digest": subject,
                    "sequence": None,
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            next_seq = conn.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 AS nxt FROM facts"
            ).fetchone()["nxt"]
            grant_id = f"grant-{next_seq}"
            conn.execute(
                "INSERT INTO grants (grant_id, plan_id, request_id, product_id, kind,"
                " subject_digest, work_id, approved_by, approver_kind, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    grant_id, plan_id, plan["request_id"], plan["product_id"], kind,
                    subject, work_id if kind == "run" else None,
                    actor.principal_id, actor.kind, now_s,
                ),
            )
            fact_kind = {
                "requirement": "requirement_approved",
                "plan": "plan_approved",
                "run": "run_approved",
                "rejection": "plan_rejected",
            }[kind]
            sequence = self._append_fact(
                conn, request_id=plan["request_id"], kind=fact_kind, actor=actor,
                command_id=command_id, digest=digest,
                before=plan["revision"], after=plan["revision"], reason=reason,
                now_s=now_s, entity_id=grant_id,
            )
            if sequence != next_seq:
                raise StoreError("internal grant sequence mismatch")
            self._ledger_insert(
                conn, actor, command_id, digest, plan["request_id"],
                plan["revision"], sequence,
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "grant_id": grant_id,
            "plan_id": plan_id,
            "kind": kind,
            "subject_digest": subject,
            "sequence": sequence,
            "replayed": False,
        }

    def approve_requirement(self, actor, command_id, payload, now, reason=None):
        return self._decide(actor, command_id, payload, now, "approve_requirement", "requirement", reason)

    def approve_plan(self, actor, command_id, payload, now, reason=None):
        return self._decide(actor, command_id, payload, now, "approve_plan", "plan", reason)

    def approve_run(self, actor, command_id, payload, now, reason=None):
        return self._decide(actor, command_id, payload, now, "approve_run", "run", reason)

    def reject_plan(self, actor, command_id, payload, now, reason=None):
        return self._decide(actor, command_id, payload, now, "reject_plan", "rejection", reason)

    def amend_plan(self, actor, command_id, payload, now, reason=None):
        """Create the next plan revision; prior approvals stop authorizing."""
        base_plan_id = payload.get("plan_id") if isinstance(payload, dict) else None
        base = self._plan_row(self._conn, base_plan_id) if isinstance(base_plan_id, str) else None
        try:
            self._validate_command_id(command_id)
            if base is None or base["product_id"] not in actor.products:
                raise NotFound(f"plan {base_plan_id} not found")
            if payload.get("mode") is not None and payload["mode"] != base["mode"]:
                raise InvalidPayload("plan mode cannot change via amend")
            self._validate_reason(reason)
            digests = self._plan_digests(payload)
            # P12-RM01: an amend that omits the allowance fields
            # inherits the base revision's policy/exemption while
            # the budget revision is unchanged; dropping them
            # silently (or under a changed budget) is rejected.
            if digests.get("allowance_omitted") and not (
                base["allowance_policy_json"] is not None or base["allowance_exempt"]
            ):
                # P12-RM01-F: a legacy base cannot be inherited into new
                # work; require an explicit fresh declaration.
                raise InvalidPayload(
                    "amend must declare an approved allowance policy or explicit exemption"
                )
            if digests.get("allowance_omitted") and (
                base["allowance_policy_json"] is not None or base["allowance_exempt"]
            ):
                if digests["budget_digest"] != base["budget_digest"]:
                    raise InvalidPayload(
                        "amend must restate the allowance policy or exemption "
                        "for the new budget revision"
                    )
                digests["allowance_policy_json"] = base["allowance_policy_json"]
                digests["allowance_policy_digest"] = base["allowance_policy_digest"]
                digests["allowance_exempt"] = base["allowance_exempt"]
                # The inherited terms are mixed into this
                # revision's plan_digest via plan_digest_material,
                # the same helper approvals uses for declared
                # policies, so the plan approval subject binds
                # them too. Mode is the base mode (amend cannot
                # change it).
                digests["plan_digest"] = plan_digest_material(
                    {
                        "requirements_digest": digests["requirements_digest"],
                        "criteria_digest": digests["criteria_digest"],
                        "target_digest": digests["target_digest"],
                        "budget_digest": digests["budget_digest"],
                        "mode": base["mode"],
                    },
                    digests["allowance_policy_digest"],
                    bool(digests["allowance_exempt"]),
                )
            if not digests.get("allowance_omitted") and digests.get("allowance_policy_json") is None and not digests.get("allowance_exempt"):
                raise InvalidPayload(
                    "amend must declare an approved allowance policy or explicit exemption"
                )
            # P12-RM02: route authority inherits on omitted amend
            # (same budget-digest guard); a newly declared authority
            # is mixed into plan_digest so approval binds it.
            if digests.get("route_omitted") and base["route_authority_json"] is not None:
                if digests["budget_digest"] != base["budget_digest"]:
                    raise InvalidPayload(
                        "amend must restate the route authority for the new budget revision"
                    )
                digests["route_authority_json"] = base["route_authority_json"]
                digests["route_authority_digest"] = base["route_authority_digest"]
            if digests.get("route_authority_digest") is not None:
                digests["plan_digest"] = plan_digest_material(
                    {
                        "requirements_digest": digests["requirements_digest"],
                        "criteria_digest": digests["criteria_digest"],
                        "target_digest": digests["target_digest"],
                        "budget_digest": digests["budget_digest"],
                        "mode": base["mode"],
                    },
                    digests.get("allowance_policy_digest"),
                    bool(digests.get("allowance_exempt", 0)),
                    route_authority_digest_value=digests["route_authority_digest"],
                )
            work_items = self._validate_work_items(payload.get("work_items"))
            authorize(actor, "amend_plan", base["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                revision = seen["outcome_version"]
                outcome = {
                    "plan_id": f"{base['request_id']}-plan-r{revision}",
                    "request_id": base["request_id"],
                    "revision": revision,
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            current = self._current_revision(conn, base["request_id"])
            if base["revision"] != current:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    StaleVersion(
                        f"plan {base_plan_id} is superseded by revision {current}",
                        current_version=current,
                    ),
                )
            plan_id, revision, sequence = self._insert_plan_revision(
                conn, actor, command_id, base["request_id"], base["product_id"],
                base["mode"], digests, work_items, now_s, reason, "plan_amended",
            )
            self._ledger_insert(
                conn, actor, command_id, digest, base["request_id"], revision, sequence
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "plan_id": plan_id,
            "request_id": base["request_id"],
            "revision": revision,
            "sequence": sequence,
            "replayed": False,
        }

    @staticmethod
    def _run_subject(plan, work_id):
        return payload_digest(
            {
                "plan_digest": plan["plan_digest"],
                "criteria_digest": plan["criteria_digest"],
                "target_digest": plan["target_digest"],
                "budget_digest": plan["budget_digest"],
                "work_id": work_id,
            },
            0,
        )

    def _plan_work(self, conn, plan_id, work_id):
        return conn.execute(
            "SELECT w.*, p.revision AS plan_revision, p.mode AS plan_mode,"
            " p.created_by AS plan_creator, p.plan_digest AS plan_digest,"
            " p.criteria_digest AS criteria_digest, p.target_digest AS target_digest,"
            " p.budget_digest AS budget_digest, p.request_id AS plan_request_id"
            " FROM work_items w JOIN plans p ON p.plan_id = w.plan_id"
            " WHERE w.plan_id = ? AND w.work_id = ?",
            (plan_id, work_id),
        ).fetchone()

    def record_work_pass(self, actor, command_id, payload, now, reason=None):
        """Record a work-item pass within one plan revision.

        Requires the plan's run grant for that work item; passes are
        keyed by (plan_id, work_id) and never carry across revisions,
        requests, or products.
        """
        plan_id = payload.get("plan_id") if isinstance(payload, dict) else None
        work_id = payload.get("work_id") if isinstance(payload, dict) else None
        work = (
            self._plan_work(self._conn, plan_id, work_id)
            if isinstance(plan_id, str) and isinstance(work_id, str)
            else None
        )
        try:
            self._validate_command_id(command_id)
            self._validate_reason(reason)
            if work is None or work["product_id"] not in actor.products:
                raise NotFound(f"work item {work_id} not found")
            authorize(actor, "record_work_pass", work["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                outcome = {
                    "work_id": work_id,
                    "plan_id": plan_id,
                    "passed": True,
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            work = self._plan_work(conn, plan_id, work_id)
            plan = self._plan_row(conn, plan_id)
            current = self._current_revision(conn, plan["request_id"])
            if plan["revision"] != current:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    StaleVersion(
                        f"plan {plan_id} is superseded by revision {current}",
                        current_version=current,
                    ),
                )
            if self._plan_rejected(conn, plan_id):
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now, PlanRejected(f"plan {plan_id} was rejected")
                )
            if work["plan_mode"] == "advisory":
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    AdvisoryMode("advisory plans cannot record work passes"),
                )
            if work["plan_creator"] == actor.principal_id:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    SelfReview("the plan creator cannot record their own work pass"),
                )
            run_grant = self._find_grant(
                conn, plan_id, "run", self._run_subject(plan, work_id), work_id=work_id
            )
            if run_grant is None:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    PrerequisiteMissing(
                        "run approval is missing for this work item",
                        missing="run_approval",
                    ),
                )
            unmet = self._deps_unmet(conn, plan_id, work_id)
            if unmet:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    DependenciesUnmet(
                        f"work {work_id} dependencies unmet: {unmet}", unmet=unmet
                    ),
                )
            existing = self._work_passed(conn, plan_id, work_id)
            if existing is not None:
                outcome = {
                    "work_id": work_id,
                    "plan_id": plan_id,
                    "passed": True,
                    "sequence": existing["sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            sequence = self._append_fact(
                conn, request_id=work["request_id"], kind="work_passed", actor=actor,
                command_id=command_id, digest=digest, before=0, after=1,
                reason=reason, now_s=now_s, entity_id=self._pass_entity(plan_id, work_id),
            )
            self._ledger_insert(conn, actor, command_id, digest, work["request_id"], 1, sequence)
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "work_id": work_id,
            "passed": True,
            "sequence": sequence,
            "replayed": False,
        }

    def _plan_status(self, conn, plan):
        if self._plan_rejected(conn, plan["plan_id"]):
            return "rejected"
        current = self._current_revision(conn, plan["request_id"])
        if plan["revision"] != current:
            return "superseded"
        if self._find_grant(conn, plan["plan_id"], "plan", plan["plan_digest"]) is not None:
            return "approved"
        return "proposed"

    def get_plan(self, actor, plan_id, now):
        try:
            authorize(actor, "read_request", None, now)
        except StoreError as exc:
            raise self._deny(actor, f"plan:{plan_id}", now, exc) from exc
        conn = self._conn
        plan = self._plan_row(conn, plan_id)
        if plan is None or plan["product_id"] not in actor.products:
            raise self._deny(
                actor, f"plan:{plan_id}", now, NotFound(f"plan {plan_id} not found")
            )
        grants = conn.execute(
            "SELECT * FROM grants WHERE plan_id = ? ORDER BY grant_id", (plan_id,)
        ).fetchall()
        items = []
        for row in conn.execute(
            "SELECT * FROM work_items WHERE plan_id = ? ORDER BY work_id", (plan_id,)
        ).fetchall():
            depends = json.loads(row["depends_on_json"])
            if self._work_passed(conn, plan_id, row["work_id"]) is not None:
                state = "passed"
            elif all(
                self._work_passed(conn, plan_id, dep) is not None for dep in depends
            ):
                state = "ready"
            else:
                state = "blocked"
            items.append(
                {
                    "work_id": row["work_id"],
                    "title": row["title"],
                    "depends_on": depends,
                    "state": state,
                }
            )
        return {
            "plan_id": plan["plan_id"],
            "request_id": plan["request_id"],
            "product_id": plan["product_id"],
            "revision": plan["revision"],
            "mode": plan["mode"],
            "status": self._plan_status(conn, plan),
            "requirements_digest": plan["requirements_digest"],
            "criteria_digest": plan["criteria_digest"],
            "target_digest": plan["target_digest"],
            "budget_digest": plan["budget_digest"],
            "plan_digest": plan["plan_digest"],
            "allowance_policy": (
                json.loads(plan["allowance_policy_json"])
                if plan["allowance_policy_json"]
                else None
            ),
            "allowance_policy_digest": plan["allowance_policy_digest"],
            "allowance_exempt": bool(plan["allowance_exempt"]),
            "route_authority": (
                json.loads(plan["route_authority_json"])
                if plan["route_authority_json"]
                else None
            ),
            "route_authority_digest": plan["route_authority_digest"],
            "created_by": plan["created_by"],
            "created_at": plan["created_at"],
            "grants": [dict(row) for row in grants],
            "work_items": items,
        }

    def run_authorization(self, work_id, plan_id=None):
        """Host-internal check: may this work item execute now? (P05 boundary.)

        ``plan_id`` is required: work IDs are only unique within a
        plan, so an unscoped check can never authorize.
        """
        conn = self._conn
        if plan_id is None:
            return {
                "authorized": False,
                "reason": "plan_id_required",
                "work_id": work_id,
                "plan_id": None,
                "plan_revision": None,
                "grant_id": None,
            }
        work = self._plan_work(conn, plan_id, work_id)
        if work is None:
            return {"authorized": False, "reason": "work_not_found", "work_id": work_id}
        plan = self._plan_row(conn, work["plan_id"])
        base = {
            "work_id": work_id,
            "plan_id": plan["plan_id"],
            "plan_revision": plan["revision"],
            "grant_id": None,
        }
        if plan["revision"] != self._current_revision(conn, plan["request_id"]):
            return {**base, "authorized": False, "reason": "plan_superseded"}
        if self._plan_rejected(conn, plan["plan_id"]):
            return {**base, "authorized": False, "reason": "plan_rejected"}
        if plan["mode"] == "advisory":
            return {**base, "authorized": False, "reason": "advisory_mode"}
        if self._find_grant(conn, plan["plan_id"], "requirement", plan["requirements_digest"]) is None:
            return {**base, "authorized": False, "reason": "missing_requirement_approval"}
        if self._find_grant(conn, plan["plan_id"], "plan", plan["plan_digest"]) is None:
            return {**base, "authorized": False, "reason": "missing_plan_approval"}
        unmet = self._deps_unmet(conn, plan["plan_id"], work_id)
        if unmet:
            return {**base, "authorized": False, "reason": "dependencies_unmet", "unmet": unmet}
        subject = self._run_subject(plan, work_id)
        run_grant = self._find_grant(conn, plan["plan_id"], "run", subject, work_id=work_id)
        if run_grant is None:
            return {**base, "authorized": False, "reason": "missing_run_approval"}
        return {
            **base,
            "authorized": True,
            "reason": "ok",
            "grant_id": run_grant["grant_id"],
            "subject_digest": subject,
        }

    # -- routing evaluations and single-slot admission (P05) -------------------

    def _next_fact_seq(self, conn):
        return conn.execute(
            "SELECT COALESCE(MAX(sequence), 0) + 1 AS nxt FROM facts"
        ).fetchone()["nxt"]

    def _insert_evaluation(self, conn, actor, payload, now_s, sequence):
        conn.execute(
            "INSERT INTO evaluations (evaluation_id, request_id, plan_id, work_id,"
            " product_id, outcome, snapshot_digest, decision_digest, catalog_revision,"
            " admission_reason, reason_refs_json, created_by, grant_id, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"eval-{sequence}", payload["request_id"], payload["plan_id"],
                payload["work_id"], payload["product_id"], payload["outcome"],
                payload["snapshot_digest"], payload.get("decision_digest"),
                payload["catalog_revision"], payload.get("admission_reason"),
                json.dumps(payload.get("reason_refs") or [], sort_keys=True),
                actor.principal_id, actor.grant_id, now_s,
            ),
        )
        return f"eval-{sequence}"

    def record_evaluation(self, actor, command_id, payload, now, reason=None, command_digest=None):
        """Persist a non-admitted Allocist evaluation (deferred/rejected/invalid/denied)."""
        try:
            self._validate_command_id(command_id)
            self._validate_reason(reason)
            if not isinstance(payload, dict):
                raise InvalidPayload("payload must be an object")
            for field in ("request_id", "plan_id", "work_id", "product_id", "outcome", "catalog_revision"):
                if not (isinstance(payload.get(field), str) and payload[field].strip()):
                    raise InvalidPayload(f"payload.{field} must be a non-empty string")
            if not self._is_digest(payload.get("snapshot_digest")):
                raise InvalidPayload("payload.snapshot_digest must be 64 lowercase hex chars")
            authorize(actor, "admit", payload["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        ledger_digest = command_digest or digest
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, ledger_digest, now)
            if seen is not None:
                outcome = {
                    "evaluation_id": f"eval-{seen['outcome_sequence']}",
                    "outcome": payload["outcome"],
                    "admitted": False,
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            self._request_in_scope(
                conn, actor, command_id, payload["request_id"], payload["product_id"], now
            )
            sequence = self._next_fact_seq(conn)
            evaluation_id = self._insert_evaluation(conn, actor, payload, now_s, sequence)
            self._append_fact(
                conn, request_id=payload["request_id"], kind="evaluation_recorded",
                actor=actor, command_id=command_id, digest=digest, before=0, after=0,
                reason=reason, now_s=now_s, entity_id=evaluation_id,
            )
            self._ledger_insert(
                conn, actor, command_id, ledger_digest, payload["request_id"], 0, sequence
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "evaluation_id": evaluation_id,
            "outcome": payload["outcome"],
            "admitted": False,
            "sequence": sequence,
            "replayed": False,
        }

    def admit_reserved(self, actor, command_id, payload, now, reason=None, command_digest=None):
        """Atomically claim the single slot and record dispatch intent.

        Pause is rechecked inside the transaction; the slot claim is a
        single compare-and-set update. Launch itself stays disabled
        in P05 — this only reserves.
        """
        try:
            self._validate_command_id(command_id)
            self._validate_reason(reason)
            if not isinstance(payload, dict):
                raise InvalidPayload("payload must be an object")
            authorize(actor, "admit", payload.get("product_id"), now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        ledger_digest = command_digest or digest
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, ledger_digest, now)
            if seen is not None:
                admission_id = f"adm-{seen['outcome_sequence']}"
                row = conn.execute(
                    "SELECT * FROM admissions WHERE admission_id = ?", (admission_id,)
                ).fetchone()
                outcome = {
                    "admission_id": admission_id,
                    "evaluation_id": row["evaluation_id"] if row else None,
                    "intent_id": f"intent-{seen['outcome_sequence']}",
                    "work_id": payload.get("work_id"),
                    "plan_id": payload.get("plan_id"),
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            self._request_in_scope(
                conn, actor, command_id, payload["request_id"], payload["product_id"], now
            )
            plan = self._plan_row(conn, payload["plan_id"])
            if (
                plan is None
                or plan["request_id"] != payload["request_id"]
                or plan["product_id"] != payload["product_id"]
            ):
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    NotFound(f"plan {payload['plan_id']} not found"),
                )
            if plan["revision"] != self._current_revision(conn, payload["request_id"]):
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    AdmissionDenied("plan was superseded", reason="plan_superseded"),
                )
            if self._plan_rejected(conn, payload["plan_id"]):
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    AdmissionDenied("plan was rejected", reason="plan_rejected"),
                )
            # P12-RM02-F (persistence boundary): direct store callers
            # cannot record admissions without route authority either.
            if plan["route_authority_json"] is None:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    AdmissionDenied(
                        "approved route authority is required for admission",
                        reason="route_authority_missing",
                    ),
                )
            # P12-RM01-F (persistence boundary): direct store callers
            # cannot record admissions for legacy plans either.
            if plan["allowance_policy_json"] is None and not plan["allowance_exempt"]:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    AdmissionDenied(
                        "plan carries no approved allowance policy or explicit exemption",
                        reason="allowance_authorization_missing",
                    ),
                )
            existing_attempt = conn.execute(
                "SELECT disposition FROM attempts WHERE plan_id = ? AND work_id = ?"
                " ORDER BY CAST(substr(attempt_id, 9) AS INTEGER) DESC LIMIT 1",
                (payload["plan_id"], payload["work_id"]),
            ).fetchone()
            if existing_attempt is not None and existing_attempt["disposition"] != "never_started":
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    DuplicateRequest(
                        "an attempt already exists for this work item",
                        reason="duplicate_request",
                    ),
                )
            paused = conn.execute(
                "SELECT paused FROM pauses WHERE product_id = ?", (payload["product_id"],)
            ).fetchone()
            if paused is not None and paused["paused"]:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    AdmissionDenied("admission paused for this product", reason="paused"),
                )
            # P12-O/RM04: allowance capacity is rechecked inside
            # this transaction (BEGIN IMMEDIATE serializes
            # admissions across connections), so slot +
            # reservation commit together or not at all. Window
            # keys were chosen at decision time; a rollover during
            # routing is caught by the dispatch gate's per-window
            # recomputation (worst case a dispatch denial).
            reservation_spec = payload.get("allowance_reservation")
            if reservation_spec is not None:
                existing_op = conn.execute(
                    "SELECT reservation_id FROM allowance_reservations"
                    " WHERE allowance_key = ? AND operation_id = ?",
                    (reservation_spec["allowance_key"], reservation_spec["operation_id"]),
                ).fetchone()
                if existing_op is not None:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        DuplicateRequest(
                            "allowance operation already reserved",
                            reason="duplicate_operation",
                        ),
                    )
                first_window = reservation_spec["windows"][0]
                win_obs = (reservation_spec.get("window_observations") or {}).get(first_window["key"], {})
                first_cutoff = win_obs.get("external_observed_at", reservation_spec.get("external_observed_at"))
                retained_sums = self._allowance_sums(
                    conn, reservation_spec["allowance_key"], first_window["key"],
                    confirmed_after_epoch=first_cutoff,
                )
                if retained_sums["retained_unknown"]:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        AdmissionDenied(
                            "an allowance reservation has unknown effects",
                            reason="unknown_effects_outstanding",
                        ),
                    )
                for window in reservation_spec["windows"]:
                    win_obs = (reservation_spec.get("window_observations") or {}).get(window["key"], {})
                    ext = win_obs.get("external_consumption", reservation_spec.get("external_consumption"))
                    cutoff = win_obs.get("external_observed_at", reservation_spec.get("external_observed_at"))
                    sums = self._allowance_sums(
                        conn, reservation_spec["allowance_key"], window["key"],
                        confirmed_after_epoch=cutoff,
                    )
                    if sums["units"] and set(sums["units"]) != {reservation_spec["unit"]}:
                        conn.execute("ROLLBACK")
                        raise self._deny(
                            actor, command_id, now,
                            AdmissionDenied(
                                "allowance unit incompatible with existing reservations",
                                reason="incompatible_unit",
                            ),
                        )
                    denominator = reservation_spec.get("denominator")
                    projected = (
                        int(ext or 0)
                        + sums["confirmed"]
                        + sums["outstanding"]
                        + reservation_spec["max_bound"]
                    )
                    if denominator is not None and projected > denominator:
                        conn.execute("ROLLBACK")
                        raise self._deny(
                            actor, command_id, now,
                            AdmissionDenied(
                                "allowance capacity exhausted in window",
                                reason="insufficient_capacity",
                            ),
                        )
                    # P12-P: hard limit and pause-on-threshold are
                    # rechecked inside this transaction, serialized
                    # against concurrent admissions/dispatch gates.
                    hard_limit = reservation_spec.get("hard_limit")
                    if hard_limit is not None and projected > hard_limit:
                        conn.execute("ROLLBACK")
                        raise self._deny(
                            actor, command_id, now,
                            AdmissionDenied(
                                "allowance hard limit exceeded",
                                reason="hard_limit_exceeded",
                            ),
                        )
                    warning = reservation_spec.get("warning_threshold")
                    # P12-RM05: latched windows deny; a newly
                    # reached threshold latches durably (separate
                    # transaction below) even though this
                    # admission rolls back.
                    if self._latch_active(
                        conn, reservation_spec["allowance_key"], window["key"]
                    ):
                        conn.execute("ROLLBACK")
                        raise self._deny(
                            actor, command_id, now,
                            AdmissionDenied(
                                "allowance pause is latched for this window",
                                reason="threshold_pause_latched",
                            ),
                        )
                    if (
                        reservation_spec.get("pause_on_threshold")
                        and warning is not None
                        and projected >= warning
                    ):
                        # The latch must survive this admission's
                        # rollback: end the admission transaction
                        # first, write the latch in its own
                        # transaction, then deny. (SAVEPOINT
                        # release would roll back with the outer
                        # transaction.) No slot/reservation was
                        # written yet at this point in the tx.
                        latch_key = reservation_spec["allowance_key"]
                        latch_window = window["key"]
                        # Nothing else has been written in this tx
                        # yet, so committing the latch row here is
                        # atomic with the threshold decision.
                        self._set_latch(
                            conn, latch_key, latch_window, actor, now_s,
                            product_id=payload.get("product_id"),
                            policy_revision_digest=(reservation_spec.get("allowance_policy_digest") or reservation_spec.get("policy_revision_digest")),
                            scope_id=reservation_spec.get("scope_id"),
                            period_key=latch_window,
                            generation=0,
                            binding="bound_v1",
                        )
                        conn.execute("COMMIT")
                        raise self._deny(
                            actor, command_id, now,
                            AdmissionDenied(
                                "allowance pause threshold reached",
                                reason="threshold_pause",
                            ),
                        )
            sequence = self._next_fact_seq(conn)
            admission_id = f"adm-{sequence}"
            intent_id = f"intent-{sequence}"
            try:
                conn.execute(
                    "INSERT INTO dispatch_intents (intent_id, admission_id, request_id,"
                    " plan_id, work_id, product_id, resource, selector, account, state,"
                    " created_by, grant_id, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'prepared', ?, ?, ?)",
                    (
                        intent_id, admission_id, payload["request_id"], payload["plan_id"],
                        payload["work_id"], payload["product_id"], payload["resource"],
                        payload["selector"], payload["account"],
                        actor.principal_id, actor.grant_id, now_s,
                    ),
                )
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    DuplicateRequest(
                        "an unresolved dispatch intent already exists for this work item",
                        reason="duplicate_request",
                    ),
                )
            claim = conn.execute(
                "UPDATE slot_state SET admission_id = ?, updated_at = ?, updated_by = ?"
                " WHERE id = 1 AND admission_id IS NULL",
                (admission_id, now_s, actor.principal_id),
            )
            if claim.rowcount != 1:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    AdmissionDenied("single slot is already reserved", reason="slot_conflict"),
                )
            evaluation_id = self._insert_evaluation(
                conn, actor, {**payload, "outcome": "selected"}, now_s, sequence
            )
            conn.execute(
                "INSERT INTO admissions (admission_id, evaluation_id, request_id, plan_id,"
                " work_id, product_id, resource, agent, selector, model, provider, account,"
                " profile, launcher_agent, adapter_executable, adapter_version, state,"
                " created_by, grant_id, created_at, max_snapshot_age_seconds)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'reserved', ?, ?, ?, ?)",
                (
                    admission_id, evaluation_id, payload["request_id"], payload["plan_id"],
                    payload["work_id"], payload["product_id"], payload["resource"],
                    payload["agent"], payload["selector"], payload["model"],
                    payload["provider"], payload["account"], payload["profile"],
                    payload["launcher_agent"], payload["adapter_executable"],
                    payload["adapter_version"], actor.principal_id, actor.grant_id, now_s,
                    payload.get("max_snapshot_age_seconds"),
                ),
            )
            if reservation_spec is not None:
                conn.execute(
                    "INSERT INTO allowance_reservations (reservation_id, admission_id,"
                    " operation_id, allowance_key, actor_id, grant_id, budget_digest,"
                    " unit, denominator, windows_json, window_key, max_bound, state,"
                    " request_bound, warning_threshold, hard_limit, pause_on_threshold,"
                    " allowance_warning, external_consumption, external_observed_at, window_observations_json, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'outstanding', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        f"rsv-{sequence}", admission_id,
                        reservation_spec["operation_id"],
                        reservation_spec["allowance_key"],
                        actor.principal_id, actor.grant_id,
                        reservation_spec["budget_digest"],
                        reservation_spec["unit"],
                        reservation_spec.get("denominator"),
                        json.dumps(reservation_spec["windows"], sort_keys=True),
                        reservation_spec["windows"][0]["key"],
                        reservation_spec["max_bound"],
                        reservation_spec.get("request_bound"),
                        reservation_spec.get("warning_threshold"),
                        reservation_spec.get("hard_limit"),
                        1 if reservation_spec.get("pause_on_threshold") else 0,
                        1 if reservation_spec.get("allowance_warning") else 0,
                        int(reservation_spec.get("external_consumption") or 0),
                        reservation_spec.get("external_observed_at"),
                        json.dumps(reservation_spec.get("window_observations") or {}, sort_keys=True, separators=(",", ":")),
                        now_s, now_s,
                    ),
                )
            fact_sequence = self._append_fact(
                conn, request_id=payload["request_id"], kind="admission_granted",
                actor=actor, command_id=command_id, digest=digest, before=0, after=0,
                reason=reason, now_s=now_s, entity_id=admission_id,
            )
            if fact_sequence != sequence:
                raise StoreError("internal admission sequence mismatch")
            self._ledger_insert(
                conn, actor, command_id, ledger_digest, payload["request_id"], 1, sequence
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "admission_id": admission_id,
            "evaluation_id": evaluation_id,
            "intent_id": intent_id,
            "work_id": payload["work_id"],
            "plan_id": payload["plan_id"],
            "sequence": sequence,
            "replayed": False,
        }

    # -- Allowance reservations (P12-O) ---------------------------------
    # Factorist owns reservations (Allocist only recommends). The
    # reservation commits atomically with the slot claim above;
    # settlement converts outstanding -> confirmed exactly once.

    def _allowance_sums(self, conn, allowance_key, window_key, now_epoch=None, confirmed_after_epoch=None):
        # Confirmed consumption (P12-RM04): a settled reservation
        # credits every window it was reserved for. Rolling
        # entries credit the period containing settlement when
        # known (by membership of the recomputed key); fixed
        # entries credit membership keys. Legacy rows without
        # descriptors credit their scalar settled_window_key.
        confirmed = 0
        for row in conn.execute(
            "SELECT windows_json, window_key, confirmed_amount, settled_window_key, updated_at"
            " FROM allowance_reservations"
            " WHERE allowance_key = ? AND state = 'settled'",
            (allowance_key,),
        ).fetchall():
            try:
                entries = [
                    entry for entry in json.loads(row["windows_json"] or "[]")
                    if isinstance(entry, dict)
                ]
            except ValueError:
                entries = []
            keys = {entry.get("key") for entry in entries}
            credited = window_key in keys or row["settled_window_key"] == window_key
            if not credited:
                # Rolling entries credit the period containing
                # the settlement instant (updated_at), so a
                # post-rollover settlement lands in the current
                # period of every reserved rolling chain.
                from .freshness import to_epoch as _settled_epoch

                settled_epoch = _settled_epoch(row["updated_at"])
                if settled_epoch is not None:
                    for entry in entries:
                        if entry.get("kind") != "rolling":
                            continue
                        try:
                            start0 = int(entry["start"])
                            duration = int(entry["end"]) - start0
                            target_start = int(str(window_key).split(":")[0])
                            target_end = int(str(window_key).split(":")[1])
                        except (KeyError, TypeError, ValueError, IndexError):
                            continue
                        if duration <= 0 or settled_epoch < start0:
                            continue
                        offset = int((settled_epoch - start0) // duration)
                        period_start = start0 + offset * duration
                        if target_start == period_start and target_end - target_start == duration:
                            credited = True
                            break
            if credited:
                # P12-RM04-F exactly-once: settlements strictly before
                # the external observation cutoff are already included
                # in the provider aggregate (external_consumption), so
                # they must not be counted again locally. Settlements
                # at/after the cutoff count locally (conservative at
                # the boundary instant).
                if confirmed_after_epoch is not None:
                    from .freshness import to_epoch as _cutoff_epoch

                    settled_epoch = _cutoff_epoch(row["updated_at"])
                    if settled_epoch is not None and settled_epoch < confirmed_after_epoch:
                        continue
                confirmed += int(row["confirmed_amount"] or 0)
        # Outstanding bounds count only against windows they were
        # reserved for (P12-RM04 dedupe): a reservation bound to a
        # disjoint rolling period must not consume capacity in
        # the current period, and vice versa. Membership is
        # computed over windows_json keys; legacy rows carry the
        # single windows[0] key.
        outstanding = 0
        for row in conn.execute(
            "SELECT windows_json, window_key, max_bound FROM allowance_reservations"
            " WHERE allowance_key = ? AND state IN ('outstanding', 'retained_unknown')",
            (allowance_key,),
        ).fetchall():
            try:
                entries = [
                    entry for entry in json.loads(row["windows_json"] or "[]")
                    if isinstance(entry, dict)
                ]
            except ValueError:
                entries = []
            keys = {entry.get("key") for entry in entries}
            if window_key in keys:
                outstanding += int(row["max_bound"] or 0)
            elif row["window_key"] == window_key:
                # Legacy/raw rows with empty descriptor lists
                # still attribute via the scalar window_key.
                outstanding += int(row["max_bound"] or 0)
            else:
                # Rollover carry (P12-O/RM04): an outstanding bound
                # reserved under a rolling period counts against
                # the next period of the same anchor chain until
                # settled; disjoint fixed/calendar windows never
                # carry into each other.
                for entry in entries:
                    if entry.get("kind") != "rolling":
                        continue
                    # The target must be a later period of this
                    # rolling chain (aligned start), not an
                    # unrelated fixed window that happens to
                    # start on a chain boundary: membership in a
                    # fixed entry of the same reservation handles
                    # the fixed case above; a bare aligned target
                    # with no rolling entry of its own in this
                    # reservation is still the rollover case
                    # only when the reservation itself is rolling.
                    try:
                        start0, duration = int(entry["start"]), int(entry["end"]) - int(entry["start"])
                        parts = str(window_key).split(":")
                        target, target_end = int(parts[0]), int(parts[1])
                    except (KeyError, TypeError, ValueError, IndexError):
                        continue
                    if (
                        duration > 0
                        and target_end - target == duration
                        and target >= start0
                        and (target - start0) % duration == 0
                        and target > start0
                    ):
                        outstanding += int(row["max_bound"] or 0)
                        break
        units = [
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT unit FROM allowance_reservations WHERE allowance_key = ?",
                (allowance_key,),
            ).fetchall()
        ]
        retained = conn.execute(
            "SELECT COUNT(*) FROM allowance_reservations"
            " WHERE allowance_key = ? AND state = 'retained_unknown'",
            (allowance_key,),
        ).fetchone()[0]
        return {
            "confirmed": int(confirmed),
            "outstanding": int(outstanding),
            "retained_unknown": int(retained),
            "units": units,
        }

    def _window_observation(self, row, window_key):
        raw = row["window_observations_json"] if "window_observations_json" in row.keys() else None
        if raw:
            try:
                data = json.loads(raw)
            except Exception:
                data = None
            if isinstance(data, dict):
                obs = data.get(window_key)
                if isinstance(obs, dict):
                    return obs
                # Stored per-window observations exist but this window key has no
                # attribution (e.g. rolling rollover to a new period). Do not
                # fall back to a legacy aggregate.
                return None
        # Legacy fallback: single observation for all windows.
        return {
            "external_consumption": int(row["external_consumption"] or 0),
            "external_observed_at": row["external_observed_at"],
        }

    def allowance_balances(self, allowance_key, window_key, confirmed_after_epoch=None):
        sums = self._allowance_sums(
            self._conn, allowance_key, window_key,
            confirmed_after_epoch=confirmed_after_epoch,
        )
        return {"allowance_key": allowance_key, "window_key": window_key, **sums}

    def get_allowance_reservation_by_admission(self, admission_id):
        row = self._conn.execute(
            "SELECT * FROM allowance_reservations WHERE admission_id = ?",
            (admission_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def get_allowance_reservation(self, allowance_key, operation_id):
        row = self._conn.execute(
            "SELECT * FROM allowance_reservations"
            " WHERE allowance_key = ? AND operation_id = ?",
            (allowance_key, operation_id),
        ).fetchone()
        return dict(row) if row is not None else None

    def _allowance_transition(self, actor, allowance_key, operation_id, now, action, actual=None, window_key=None, bound_attempt_id=None, bound_fingerprint=None):
        # Amount/window validation runs inside the transaction,
        # after existence and actor checks (documented order:
        # existence -> actor -> state/amount), so a malformed
        # amount never masks unknown_reservation/actor_mismatch.
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM allowance_reservations"
                " WHERE allowance_key = ? AND operation_id = ?",
                (allowance_key, operation_id),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, f"allowance:{operation_id}", now,
                    AdmissionDenied("unknown allowance reservation", reason="unknown_reservation"),
                )
            if row["actor_id"] != actor.principal_id:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, f"allowance:{operation_id}", now,
                    AdmissionDenied("reservation belongs to another actor", reason="actor_mismatch"),
                )
            if action in ("settle", "resolve_unknown"):
                # P12-RM04: the settlement window must be one of
                # the windows this reservation was made under
                # (rolling entries may roll forward to a later
                # aligned period containing settlement time).
                reserved_keys = set()
                try:
                    reserved_entries = [
                        entry for entry in json.loads(row["windows_json"] or "[]")
                        if isinstance(entry, dict)
                    ]
                except ValueError:
                    reserved_entries = []
                for entry in reserved_entries:
                    if entry.get("key"):
                        reserved_keys.add(entry["key"])
                    if entry.get("kind") == "rolling":
                        try:
                            start0 = int(entry["start"])
                            duration = int(entry["end"]) - start0
                            epoch_now = parse_time(now).timestamp()
                        except (KeyError, TypeError, ValueError):
                            continue
                        if duration > 0 and epoch_now >= start0:
                            offset = int((epoch_now - start0) // duration)
                            reserved_keys.add(
                                f"{start0 + offset * duration}:{start0 + (offset + 1) * duration}"
                            )
                if row["window_key"]:
                    reserved_keys.add(row["window_key"])
                # Rollover settlement may credit any later aligned
                # period of a reserved rolling chain.
                try:
                    target_start = int(str(window_key).split(":")[0])
                except (TypeError, ValueError):
                    target_start = None
                if target_start is not None:
                    for entry in reserved_entries:
                        if entry.get("kind") != "rolling":
                            continue
                        try:
                            start0 = int(entry["start"])
                            duration = int(entry["end"]) - start0
                        except (KeyError, TypeError, ValueError):
                            continue
                        try:
                            target_end = int(str(window_key).split(":")[1])
                        except (TypeError, ValueError, IndexError):
                            target_end = None
                        if (
                            duration > 0
                            and target_end is not None
                            and target_end - target_start == duration
                            and target_start >= start0
                            and (target_start - start0) % duration == 0
                        ):
                            reserved_keys.add(window_key)
                if window_key not in reserved_keys:
                    conn.execute("ROLLBACK")
                    raise self._deny(actor, f"allowance:{operation_id}", now, AdmissionDenied("settlement window is not one of the reserved windows", reason="invalid_window_key"))
                if not (
                    isinstance(actual, int)
                    and not isinstance(actual, bool)
                    and 0 <= actual <= 2**63 - 1
                ):
                    conn.execute("ROLLBACK")
                    raise self._deny(actor, f"allowance:{operation_id}", now, AdmissionDenied("settled amount must be a non-negative integer within the SQLite INTEGER range", reason="invalid_actual"))
                if not _valid_window_key(window_key):
                    conn.execute("ROLLBACK")
                    raise self._deny(actor, f"allowance:{operation_id}", now, AdmissionDenied("settlement window key is malformed", reason="invalid_window_key"))
            if action == "settle" and bound_fingerprint is not None:
                # P12-TB10: revalidate the verified effective evidence
                # version inside the settlement transaction itself, so
                # a correction/evidence change that committed after
                # the disposition was selected holds instead of
                # settling a stale disposition.
                if bound_attempt_id is None or self._effective_fingerprint(bound_attempt_id) != bound_fingerprint:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, f"allowance:{operation_id}", now,
                        AdmissionDenied(
                            "effective evidence changed before settlement commit",
                            reason="effective_version_drift",
                        ),
                    )
            state = row["state"]
            updates = {}
            if action == "settle":
                if state == "settled":
                    conn.execute("ROLLBACK")
                    raise self._deny(actor, f"allowance:{operation_id}", now, AdmissionDenied("reservation already settled", reason="already_settled"))
                if state == "released":
                    conn.execute("ROLLBACK")
                    raise self._deny(actor, f"allowance:{operation_id}", now, AdmissionDenied("reservation already released", reason="reservation_released"))
                if state == "retained_unknown":
                    conn.execute("ROLLBACK")
                    raise self._deny(actor, f"allowance:{operation_id}", now, AdmissionDenied("resolve_unknown is the only exit from retained state", reason="retained_unknown"))
                updates = {"state": "settled", "confirmed_amount": actual, "settled_window_key": window_key, "overrun": 1 if actual > row["max_bound"] else 0}
            elif action == "resolve_unknown":
                if state == "settled":
                    conn.execute("ROLLBACK")
                    raise self._deny(actor, f"allowance:{operation_id}", now, AdmissionDenied("reservation already settled", reason="already_settled"))
                if state != "retained_unknown":
                    conn.execute("ROLLBACK")
                    raise self._deny(actor, f"allowance:{operation_id}", now, AdmissionDenied("reservation is not retained unknown", reason="not_retained_unknown"))
                updates = {"state": "settled", "confirmed_amount": actual, "settled_window_key": window_key, "overrun": 1 if actual > row["max_bound"] else 0}
            elif action == "release":
                if state == "settled":
                    conn.execute("ROLLBACK")
                    raise self._deny(actor, f"allowance:{operation_id}", now, AdmissionDenied("reservation already settled", reason="already_settled"))
                if state == "released":
                    conn.execute("ROLLBACK")
                    raise self._deny(actor, f"allowance:{operation_id}", now, AdmissionDenied("reservation already released", reason="already_released"))
                if state == "retained_unknown":
                    conn.execute("ROLLBACK")
                    raise self._deny(actor, f"allowance:{operation_id}", now, AdmissionDenied("unknown effects must be resolved explicitly", reason="unknown_effects_outstanding"))
                updates = {"state": "released"}
            elif action == "mark_unknown":
                if state != "outstanding":
                    conn.execute("ROLLBACK")
                    raise self._deny(actor, f"allowance:{operation_id}", now, AdmissionDenied("only outstanding reservations can be marked unknown", reason="invalid_transition"))
                updates = {"state": "retained_unknown"}
            assignments = ", ".join(f"{k} = ?" for k in updates)
            conn.execute(
                f"UPDATE allowance_reservations SET {assignments}, updated_at = ?"
                " WHERE reservation_id = ?",
                (*updates.values(), now_s, row["reservation_id"]),
            )
            # P12-RM09: fault-injection point before settlement commit
            # (interruption here rolls back; retry settles exactly once).
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return self.get_allowance_reservation(allowance_key, operation_id)

    def _effective_fingerprint(self, attempt_id):
        """Digest of every input that decides a settlement disposition.

        Binds a settlement to the verified effective evidence version:
        effective evidence rows (corrections applied), correction chain
        versions/proofs, latest verification, context link revision,
        and the attempt report/state. Any drift changes the digest.
        """
        conn = self._conn
        attempt = conn.execute(
            "SELECT report_digest, state, disposition, request_id FROM attempts WHERE attempt_id = ?",
            (attempt_id,),
        ).fetchone()
        verification = conn.execute(
            "SELECT verification_id, result, tree_digest FROM verifications WHERE attempt_id = ?"
            " ORDER BY CAST(substr(verification_id, 14) AS INTEGER) DESC LIMIT 1",
            (attempt_id,),
        ).fetchone()
        link = conn.execute(
            "SELECT head_revision FROM context_links WHERE request_id = ?",
            (attempt["request_id"] if attempt else None,),
        ).fetchone() if attempt else None
        effective, corrections = self._effective_evidence(attempt_id)
        material = {
            "attempt": dict(attempt) if attempt else None,
            "verification": dict(verification) if verification else None,
            "head_revision": link["head_revision"] if link else None,
            "effective": sorted(
                (dict(r) for r in effective), key=lambda r: str(r.get("evidence_id"))),
            "corrections": sorted(
                ({"evidence_id": c.get("evidence_id"), "version": c.get("version"),
                  "registered_source_digest": c.get("registered_source_digest"),
                  "original_digest": c.get("original_digest")} for c in corrections),
                key=lambda c: (str(c["evidence_id"]), c["version"] or 0)),
        }
        return hashlib.sha256(canonical_json(material).encode("utf-8")).hexdigest()

    def settle_allowance_reservation(self, actor, allowance_key, operation_id, actual, now, window_key, *, bound_attempt_id=None, bound_fingerprint=None):
        return self._allowance_transition(
            actor, allowance_key, operation_id, now, "settle", actual=actual,
            window_key=window_key, bound_attempt_id=bound_attempt_id,
            bound_fingerprint=bound_fingerprint)

    def resolve_allowance_unknown(self, actor, allowance_key, operation_id, actual, now, window_key):
        return self._allowance_transition(actor, allowance_key, operation_id, now, "resolve_unknown", actual=actual, window_key=window_key)

    def release_allowance_reservation(self, actor, allowance_key, operation_id, now):
        return self._allowance_transition(actor, allowance_key, operation_id, now, "release")

    def mark_allowance_unknown(self, actor, allowance_key, operation_id, now):
        return self._allowance_transition(actor, allowance_key, operation_id, now, "mark_unknown")

    def _resume_blocking_reason(self, conn, allowance_key, now):
        """Tx-safe revalidation for resume. Returns blocking reason or None.

        Ignores threshold_pause/threshold_pause_latched (the condition being
        cleared). Preserves latch-only resume when context is verifiable.
        """
        rows = conn.execute(
            "SELECT * FROM allowance_reservations WHERE allowance_key=? AND state IN ('outstanding','retained_unknown')",
            (allowance_key,),
        ).fetchall()
        if not rows:
            # Latch-only resume is valid when scope/authority were verified.
            return None
        from .freshness import to_epoch as _to_epoch
        epoch_now = _to_epoch(now) if now is not None else None
        for row in rows:
            if row["state"] == "retained_unknown":
                return "unknown_effects_outstanding"
            windows = json.loads(row["windows_json"] or "[]")
            if not windows:
                windows = [{"kind": "fixed_request_count", "key": row["window_key"]}] if row["window_key"] else []
            for entry in windows:
                kind = entry.get("kind")
                if kind == "rolling":
                    start0, end0 = entry.get("start"), entry.get("end")
                    if epoch_now is not None and isinstance(start0, int) and isinstance(end0, int) and end0 > start0:
                        if epoch_now < start0:
                            return "window_expired"
                        duration = end0 - start0
                        offset = int((epoch_now - start0) // duration)
                        key = f"{start0 + offset * duration}:{start0 + (offset + 1) * duration}"
                    else:
                        key = entry.get("key") or row["window_key"]
                elif kind == "fixed":
                    if epoch_now is not None and not (entry.get("start") <= epoch_now < entry.get("end")):
                        return "window_expired"
                    key = entry.get("key") or row["window_key"]
                else:
                    key = entry.get("key") or row["window_key"]
                obs = self._window_observation(row, key)
                if obs is None:
                    return "ambiguous_sharing"
                if obs.get("coverage") != "whole_attempt":
                    return "partial_coverage"
                expires_at = obs.get("expires_at")
                if epoch_now is not None and expires_at is not None:
                    from .freshness import to_epoch as _exp_epoch
                    exp = _exp_epoch(expires_at)
                    if exp is not None and epoch_now >= exp:
                        return "stale_evidence"
                sums = self._allowance_sums(conn, row["allowance_key"], key, confirmed_after_epoch=obs.get("external_observed_at"))
                if sums.get("retained_unknown"):
                    return "unknown_effects_outstanding"
                projected = int(obs.get("external_consumption") or 0) + sums["confirmed"] + sums["outstanding"]
                if row["denominator"] is not None and projected > row["denominator"]:
                    return "insufficient_capacity"
                if row["hard_limit"] is not None and projected > row["hard_limit"]:
                    return "hard_limit_exceeded"
        return None

    def allowance_dispatch_gate(self, actor, admission_id=None, internal_calls=None, now=None):
        # Backward-compatible shim: legacy callers passed
        # admission_id positionally as the first argument.
        if admission_id is None and actor is not None and not hasattr(actor, "principal_id"):
            admission_id, actor = actor, None
        """Revalidate allowance thresholds against current balances.

        Every window the reservation was made under is checked:
        rolling entries recompute to the period containing `now`
        (rollover carry), fixed entries must still contain
        `now`; a window no longer applicable denies
        `window_expired`. Fast path: admissions without a
        reservation return allow without a write transaction.
        """
        conn = self._conn
        # P12-RM01-F (dispatch boundary): a legacy plan with neither a
        # stored policy nor an explicit exemption denies even on the
        # no-reservation fast path. Caller-supplied estimates/policies
        # cannot substitute for plan approval.
        if admission_id is not None:
            _adm = conn.execute(
                "SELECT plan_id FROM admissions WHERE admission_id = ?", (admission_id,)
            ).fetchone()
            if _adm is not None:
                _plan = conn.execute(
                    "SELECT allowance_policy_json, allowance_exempt FROM plans WHERE plan_id = ?",
                    (_adm["plan_id"],),
                ).fetchone()
                if _plan is not None and _plan["allowance_policy_json"] is None and not _plan["allowance_exempt"]:
                    return {"outcome": "deny", "reason": "allowance_authorization_missing", "projected": None}
        probe = conn.execute(
            "SELECT reservation_id FROM allowance_reservations WHERE admission_id = ?",
            (admission_id,),
        ).fetchone()
        if probe is None:
            return {"outcome": "allow", "reason": None, "projected": None}
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM allowance_reservations WHERE admission_id = ?",
                (admission_id,),
            ).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return {"outcome": "allow", "reason": None, "projected": None}
            if row["state"] == "retained_unknown":
                conn.execute("COMMIT")
                return {"outcome": "deny", "reason": "unknown_effects_outstanding", "projected": None}
            if row["state"] != "outstanding":
                conn.execute("COMMIT")
                return {"outcome": "deny", "reason": "reservation_not_outstanding", "projected": None}
            # P12-RM06: caller-supplied internal_calls is advisory
            # only. When supplied it must still be well-formed,
            # but the enforceable bound is the reservation row's
            # request_bound, enforced by the CountingSender at
            # the adapter boundary — a low false estimate cannot
            # relax it, and a high estimate cannot tighten it
            # here. Omitted estimates are fine (sender counting
            # is authoritative); malformed ones deny.
            if internal_calls is not None and not (
                isinstance(internal_calls, int)
                and not isinstance(internal_calls, bool)
                and 0 <= internal_calls <= 2**63 - 1
            ):
                conn.execute("COMMIT")
                return {"outcome": "deny", "reason": "fanout_malformed", "projected": None}
            if row["request_bound"] is None or row["request_bound"] <= 0:
                # P12-RM06: a reservation without a proven bound is
                # unknown fan-out; refuse before starting. (Legacy
                # pre-RM06 rows stay held until reconciled/settled
                # through their existing paths — the gate denies
                # new dispatches only.)
                conn.execute("COMMIT")
                return {"outcome": "deny", "reason": "fanout_unbounded", "projected": None}
            windows = json.loads(row["windows_json"] or "[]")
            epoch_now = None
            if now is not None:
                from .freshness import to_epoch as _to_epoch

                epoch_now = _to_epoch(now)
            projected = 0
            for entry in windows:
                kind = entry.get("kind")
                if kind == "rolling":
                    start0, end0 = entry.get("start"), entry.get("end")
                    if epoch_now is not None and isinstance(start0, int) and isinstance(end0, int) and end0 > start0:
                        if epoch_now < start0:
                            conn.execute("COMMIT")
                            return {"outcome": "deny", "reason": "window_expired", "projected": None}
                        duration = end0 - start0
                        offset = int((epoch_now - start0) // duration)
                        key = f"{start0 + offset * duration}:{start0 + (offset + 1) * duration}"
                    else:
                        key = entry.get("key") or row["window_key"]
                elif kind == "fixed":
                    if epoch_now is not None and not (entry.get("start") <= epoch_now < entry.get("end")):
                        conn.execute("COMMIT")
                        return {"outcome": "deny", "reason": "window_expired", "projected": None}
                    key = entry.get("key") or row["window_key"]
                elif kind == "fixed_request_count":
                    key = "fixed"
                else:
                    key = entry.get("key") or row["window_key"]
                obs = self._window_observation(row, key)
                # P12-AC04: recheck coverage/expiry/cutoff attribution per window.
                has_obs = bool(row["window_observations_json"]) if "window_observations_json" in row.keys() else False
                multi_window = len(windows) > 1
                if has_obs and obs is None:
                    conn.execute("COMMIT")
                    return {"outcome": "deny", "reason": "ambiguous_sharing", "projected": None}
                # P12-AC05: legacy multi-window rows with an ambiguous old aggregate
                # (no per-window observations) get no new dispatch rights.
                if multi_window and not has_obs:
                    conn.execute("COMMIT")
                    return {"outcome": "deny", "reason": "ambiguous_sharing", "projected": None}
                if has_obs and obs is not None:
                    identity = obs.get("identity")
                    if multi_window and (not isinstance(identity, str) or not identity.strip()):
                        conn.execute("COMMIT")
                        return {"outcome": "deny", "reason": "ambiguous_sharing", "projected": None}
                    if multi_window and obs.get("coverage") != "whole_attempt":
                        conn.execute("COMMIT")
                        return {"outcome": "deny", "reason": "partial_coverage", "projected": None}
                    observed_at = obs.get("observed_at")
                    expires_at = obs.get("expires_at")
                    from .freshness import to_epoch as _epoch
                    obs_epoch = _epoch(observed_at)
                    exp_epoch = _epoch(expires_at) if expires_at is not None else None
                    if multi_window:
                        if obs_epoch is None:
                            conn.execute("COMMIT")
                            return {"outcome": "deny", "reason": "stale_evidence", "projected": None}
                        if exp_epoch is None or (epoch_now is not None and exp_epoch <= epoch_now):
                            conn.execute("COMMIT")
                            return {"outcome": "deny", "reason": "stale_evidence", "projected": None}
                        # Observation must fall within the active window.
                        if kind == "fixed" and not (entry.get("start") <= obs_epoch < entry.get("end")):
                            conn.execute("COMMIT")
                            return {"outcome": "deny", "reason": "outside_window", "projected": None}
                        if kind == "rolling":
                            try:
                                ks, ke = [int(x) for x in key.split(":", 1)]
                            except Exception:
                                ks, ke = None, None
                            if ks is None or not (ks <= obs_epoch < ke):
                                conn.execute("COMMIT")
                                return {"outcome": "deny", "reason": "outside_window", "projected": None}
                    else:
                        # Single-window new-style observation: recheck expiry when present.
                        if expires_at is not None:
                            if exp_epoch is None or (epoch_now is not None and exp_epoch <= epoch_now):
                                conn.execute("COMMIT")
                                return {"outcome": "deny", "reason": "stale_evidence", "projected": None}
                        # If expires_at is missing on a new-style row, treat as stale.
                        elif has_obs:
                            conn.execute("COMMIT")
                            return {"outcome": "deny", "reason": "stale_evidence", "projected": None}
                if obs is None:
                    # No stored observation for this window key and no legacy fallback.
                    conn.execute("COMMIT")
                    return {"outcome": "deny", "reason": "ambiguous_sharing", "projected": None}
                sums = self._allowance_sums(
                    conn, row["allowance_key"], key,
                    confirmed_after_epoch=obs.get("external_observed_at"),
                )
                if sums.get("retained_unknown"):
                    conn.execute("COMMIT")
                    return {"outcome": "deny", "reason": "unknown_effects_outstanding", "projected": None}
                window_projected = (
                    int(obs.get("external_consumption") or 0)
                    + sums["confirmed"]
                    + sums["outstanding"]
                )
                projected = max(projected, window_projected)
                if row["denominator"] is not None and window_projected > row["denominator"]:
                    conn.execute("COMMIT")
                    return {"outcome": "deny", "reason": "insufficient_capacity", "projected": window_projected}
                if row["hard_limit"] is not None and window_projected > row["hard_limit"]:
                    conn.execute("COMMIT")
                    return {"outcome": "deny", "reason": "hard_limit_exceeded", "projected": window_projected}
                if self._latch_active(conn, row["allowance_key"], key):
                    conn.execute("COMMIT")
                    return {"outcome": "deny", "reason": "threshold_pause_latched", "projected": None}
                if (
                    row["pause_on_threshold"]
                    and row["warning_threshold"] is not None
                    and window_projected >= row["warning_threshold"]
                ):
                    latch_key = row["allowance_key"]
                    latch_window = key
                    if actor is not None:
                        admission_row = conn.execute(
                            "SELECT product_id FROM admissions WHERE admission_id = ?",
                            (admission_id,),
                        ).fetchone()
                        self._set_latch(
                            conn, latch_key, latch_window, actor,
                            format_time(now) if now is not None else row["updated_at"],
                            product_id=admission_row["product_id"] if admission_row else None,
                            policy_revision_digest=None,
                            scope_id=None,
                            period_key=key,
                            generation=0,
                            binding="bound_v1",
                            admission_id=admission_id,
                        )
                    conn.execute("COMMIT")
                    return {"outcome": "deny", "reason": "threshold_pause", "projected": window_projected}
            if not windows:
                # Legacy descriptor-less rows: scalar window sums.
                sums = self._allowance_sums(
                    conn, row["allowance_key"], row["window_key"],
                    confirmed_after_epoch=row["external_observed_at"],
                )
                if sums.get("retained_unknown"):
                    conn.execute("COMMIT")
                    return {"outcome": "deny", "reason": "unknown_effects_outstanding", "projected": None}
                projected = (
                    int(row["external_consumption"] or 0)
                    + sums["confirmed"]
                    + sums["outstanding"]
                )
                if row["denominator"] is not None and projected > row["denominator"]:
                    conn.execute("COMMIT")
                    return {"outcome": "deny", "reason": "insufficient_capacity", "projected": projected}
                if row["hard_limit"] is not None and projected > row["hard_limit"]:
                    conn.execute("COMMIT")
                    return {"outcome": "deny", "reason": "hard_limit_exceeded", "projected": projected}
                if self._latch_active(conn, row["allowance_key"], row["window_key"]):
                    conn.execute("COMMIT")
                    return {"outcome": "deny", "reason": "threshold_pause_latched", "projected": None}
                if (
                    row["pause_on_threshold"]
                    and row["warning_threshold"] is not None
                    and projected >= row["warning_threshold"]
                ):
                    if actor is not None:
                        admission_row = conn.execute(
                            "SELECT product_id FROM admissions WHERE admission_id = ?",
                            (admission_id,),
                        ).fetchone()
                        self._set_latch(
                            conn, row["allowance_key"], row["window_key"], actor,
                            format_time(now) if now is not None else row["updated_at"],
                            product_id=admission_row["product_id"] if admission_row else None,
                            policy_revision_digest=None,
                            scope_id=None,
                            period_key=row["window_key"],
                            generation=0,
                            binding="bound_v1",
                            admission_id=admission_id,
                        )
                    conn.execute("COMMIT")
                    return {"outcome": "deny", "reason": "threshold_pause", "projected": projected}
            conn.execute("COMMIT")
            return {"outcome": "allow", "reason": None, "projected": projected}
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise

    # -- Billing reconciliation evidence (P12-R, D5) ---------------------
    # Scoped references only: ids/digests/timestamps/amounts. Raw
    # records (bodies, prompts, logs, credentials) are rejected
    # by key scan and never stored. Real external identifiers in
    # any deployment live in the evidence the operator records
    # here under the same scoped-reference discipline; fixtures
    # in this repository use fictional ids only.

    _EVIDENCE_KINDS = (
        "allocist_decision",
        "admission",
        "external_launch",
        "receipt_report",
        "artifact_verdict",
        "contextist_record",
        "billing_line",
    )
    _EVIDENCE_INT_FIELDS = (
        "amount", "window_start", "window_end",
        "started_at", "ended_at", "reported_at",
    )
    # P12-AC08: authoritative attesting source per kind. Recorded
    # evidence must carry exactly this source; missing or different
    # source fails closed at evaluation (legacy rows included).
    _EVIDENCE_SOURCES = {
        "allocist_decision": "allocist",
        "admission": "factorist_admission",
        "external_launch": "external_launch",
        "receipt_report": "delegist_receipt",
        "artifact_verdict": "independent_verification",
        "contextist_record": "contextist",
        "billing_line": "provider_billing",
    }
    _EVIDENCE_STR_FIELDS = (
        "digest", "account", "model", "selector", "artifact_digest",
        "revision", "launch_id", "decision_id", "admission_id",
        "currency", "usage_scope", "status", "unit", "claimed_attempt_id",
        "source",
    )
    # P12-TB08: externally-sourced kinds whose decision-bearing
    # fields must additionally agree with an independently captured
    # host-resolver row (resolved_facts). Caller-supplied source
    # tokens/claimed IDs alone can never match for these kinds.
    _EXTERNAL_EVIDENCE_KINDS = ("external_launch", "billing_line")
    _EXTERNAL_DECISION_FIELDS = {
        "external_launch": ("selector", "account", "started_at", "ended_at"),
        "billing_line": (
            "amount", "currency", "unit", "account", "model", "status",
            "usage_scope", "window_start", "window_end", "reported_at",
        ),
    }

    def resolve_evidence_fact(self, *, kind, scope, reference, now):
        """Read-only host-resolver lookup. Default unavailable."""
        from .evidence_resolver import resolve_fact
        if not isinstance(kind, str) or not kind:
            return {"status": "unresolved", "reason": "kind_mismatch", "kind": kind}
        if not isinstance(scope, dict) or not isinstance(reference, dict):
            return {"status": "unresolved", "reason": "scope_mismatch", "kind": kind}
        return resolve_fact(kind=kind, scope=scope, reference=reference, now=now, resolver=self._evidence_resolver)

    def capture_resolved_fact(self, actor, command_id, payload, now, reason=None):
        """Capture an immutable fact resolved by the host resolver.

        Caller supplies only reference/scope/kind; fact content is
        resolved independently. Self-issued content is never trusted.
        """
        try:
            self._validate_command_id(command_id)
            self._validate_reason(reason)
            if not isinstance(payload, dict):
                raise InvalidPayload("resolved fact payload must be an object")
            product_id = payload.get("product_id")
            kind = payload.get("kind")
            scope = payload.get("scope")
            reference = payload.get("reference")
            subject = payload.get("subject")
            if not isinstance(product_id, str) or not product_id.strip():
                raise AdmissionDenied("product_id is required", reason="scope_mismatch")
            if not isinstance(kind, str) or kind not in self._EVIDENCE_KINDS:
                raise AdmissionDenied("unknown evidence kind", reason="evidence_kind_invalid")
            if not isinstance(scope, dict) or not scope:
                raise AdmissionDenied("scope must be a non-empty object", reason="scope_mismatch")
            if not isinstance(reference, dict):
                raise AdmissionDenied("reference must be an object", reason="source_not_found")
            if subject is not None and not isinstance(subject, dict):
                raise AdmissionDenied("subject must be an object", reason="field_mismatch")
            allowed = {"product_id", "kind", "scope", "reference", "subject"}
            unknown = sorted(set(payload.keys()) - allowed)
            if unknown:
                raise AdmissionDenied("unknown resolved fact payload fields", reason="field_mismatch")
            # Caller must not supply trusted fact content.
            forbidden = {"source_content_digest", "normalized_row_digest", "row_locator", "fields", "observed_at", "source_authority", "source_revision"}
            leaked = sorted(forbidden.intersection(payload.keys()))
            if leaked:
                raise AdmissionDenied("fact content must come from host resolver, not caller", reason="field_mismatch")
            for k in reference:
                if not isinstance(k, str):
                    raise AdmissionDenied("reference keys must be strings", reason="field_mismatch")
            if not isinstance(reference.get("source_id"), str) or not reference["source_id"].strip():
                raise AdmissionDenied("reference.source_id is required", reason="source_not_found")
            if not isinstance(reference.get("source_revision"), str) or not reference["source_revision"].strip():
                raise AdmissionDenied("reference.source_revision is required", reason="version_drift")
            if not isinstance(reference.get("source_content_digest"), str) or not reference["source_content_digest"].strip():
                raise AdmissionDenied("reference.source_content_digest is required", reason="source_digest_mismatch")
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc

        # Authorization (before any capture side effect).
        if product_id not in actor.products:
            raise self._deny(actor, command_id, now, NotFound(f"product {product_id} not found"))
        try:
            authorize(actor, "record_observation", product_id, now)
        except StoreError as exc:
            raise self._deny(actor, command_id, now, exc) from exc

        # Resolve outside write lock.
        resolved = self.resolve_evidence_fact(kind=kind, scope=scope, reference=reference, now=now)
        if resolved.get("status") != "resolved":
            raise self._deny(
                actor, command_id, now,
                AdmissionDenied("evidence fact unresolved", reason=resolved.get("reason", "resolver_unavailable")),
            )
        required = ("kind","scope","subject","source_authority","source_id","source_revision","source_content_digest","row_locator","normalized_row_digest","observed_at","fields")
        for req in required:
            if req not in resolved:
                raise self._deny(actor, command_id, now, AdmissionDenied("resolved fact missing required field", reason="field_mismatch"))
        if resolved["kind"] != kind:
            raise self._deny(actor, command_id, now, AdmissionDenied("resolved fact kind mismatch", reason="kind_mismatch"))
        for text_field in ("source_authority","source_id","source_revision","source_content_digest","row_locator","normalized_row_digest"):
            if not isinstance(resolved.get(text_field), str) or not resolved[text_field].strip():
                raise self._deny(actor, command_id, now, AdmissionDenied("resolved fact field invalid", reason="field_mismatch"))
        if not isinstance(resolved.get("fields"), dict) or not isinstance(resolved.get("scope"), dict) or not isinstance(resolved.get("subject"), dict):
            raise self._deny(actor, command_id, now, AdmissionDenied("resolved fact shape invalid", reason="field_mismatch"))
        # Bind declared subject/scope: caller-supplied subject must match if provided.
        if subject is not None:
            for k, v in subject.items():
                if resolved.get("subject", {}).get(k) != v:
                    raise self._deny(actor, command_id, now, AdmissionDenied("subject mismatch", reason="field_mismatch"))
        for k, v in scope.items():
            if resolved.get("scope", {}).get(k) != v:
                raise self._deny(actor, command_id, now, AdmissionDenied("scope mismatch", reason="scope_mismatch"))
        # Reference binding: resolved fact must match the pinned reference.
        if resolved.get("source_id") != reference.get("source_id"):
            raise self._deny(actor, command_id, now, AdmissionDenied("source id mismatch", reason="source_not_found"))
        if resolved.get("source_revision") != reference.get("source_revision"):
            raise self._deny(actor, command_id, now, AdmissionDenied("source revision mismatch", reason="version_drift"))
        if resolved.get("source_content_digest") != reference.get("source_content_digest"):
            raise self._deny(actor, command_id, now, AdmissionDenied("source digest mismatch", reason="source_digest_mismatch"))
        # Defense in depth: reject raw/secret-like keys in resolved fields.
        def _scan_raw(value, path="fields"):
            if isinstance(value, dict):
                for kk, vv in value.items():
                    if any(tok in str(kk).lower() for tok in ("raw", "body", "prompt", "log", "secret", "credential", "password")):
                        raise AdmissionDenied("raw/secret content is not accepted in resolved facts", reason="evidence_raw_forbidden")
                    _scan_raw(vv, path + "." + str(kk))
            elif isinstance(value, list):
                for i, vv in enumerate(value):
                    _scan_raw(vv, path + f"[{i}]")
        try:
            _scan_raw(resolved.get("fields", {}))
            _scan_raw(resolved.get("subject", {}), "subject")
        except StoreError as exc:
            raise self._deny(actor, command_id, now, exc) from exc
        # Cutoff: observed_at must not be after decision time.
        try:
            observed_s = format_time(resolved["observed_at"])
            now_s_check = format_time(now)
        except Exception as exc:
            raise self._deny(actor, command_id, now, AdmissionDenied("invalid observed_at", reason="cutoff_missing")) from exc
        if observed_s > now_s_check:
            raise self._deny(actor, command_id, now, AdmissionDenied("resolved fact observed after decision time", reason="stale_evidence"))

        now_s = format_time(now)
        normalized_digest = hashlib.sha256(canonical_json(resolved["fields"]).encode("utf-8")).hexdigest()
        if resolved.get("normalized_row_digest") != normalized_digest:
            raise self._deny(actor, command_id, now, AdmissionDenied("normalized row digest mismatch", reason="source_digest_mismatch"))

        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Verify pinned revision again at commit.
            resolved2 = self.resolve_evidence_fact(kind=kind, scope=scope, reference=reference, now=now)
            if resolved2.get("status") != "resolved":
                conn.execute("ROLLBACK")
                raise self._deny(actor, command_id, now, AdmissionDenied("evidence fact unresolved at commit", reason=resolved2.get("reason", "resolver_unavailable")))
            for field in ("kind", "source_authority", "source_id", "source_revision", "source_content_digest", "row_locator", "normalized_row_digest", "observed_at"):
                if resolved2.get(field) != resolved.get(field):
                    conn.execute("ROLLBACK")
                    raise self._deny(actor, command_id, now, AdmissionDenied("resolved fact changed before commit", reason="version_drift"))
            if resolved2.get("fields") != resolved.get("fields") or resolved2.get("scope") != resolved.get("scope") or resolved2.get("subject") != resolved.get("subject"):
                conn.execute("ROLLBACK")
                raise self._deny(actor, command_id, now, AdmissionDenied("resolved fact changed before commit", reason="version_drift"))

            existing = conn.execute(
                """SELECT * FROM resolved_facts
                   WHERE product_id=? AND kind=? AND source_authority=? AND source_id=? AND source_revision=?
                     AND source_content_digest=? AND row_locator=? AND normalized_row_digest=?""",
                (product_id, resolved["kind"], resolved["source_authority"], resolved["source_id"], resolved["source_revision"],
                 resolved["source_content_digest"], resolved["row_locator"], resolved["normalized_row_digest"]),
            ).fetchone()
            if existing is not None:
                existing_dict = dict(existing)
                existing_subject = json.loads(existing_dict["subject_json"])
                existing_scope = json.loads(existing_dict["scope_json"])
                existing_fields = json.loads(existing_dict["fields_json"])
                # Same immutable identity must not mask conflicting content.
                if existing_subject != resolved.get("subject", {}) or existing_scope != resolved.get("scope", {}) or existing_fields != resolved.get("fields", {}):
                    conn.execute("ROLLBACK")
                    raise self._deny(actor, command_id, now, AdmissionDenied("resolved fact conflicts with existing capture", reason="conflict"))
                conn.execute("COMMIT")
                return {**existing_dict, "subject": existing_subject, "scope": existing_scope, "fields": existing_fields, "replayed": True}

            next_id = conn.execute(
                "SELECT COALESCE(MAX(CAST(substr(fact_id, 6) AS INTEGER)), 0) + 1 FROM resolved_facts"
            ).fetchone()[0]
            fact_id = f"fact-{next_id}"
            row = {
                "fact_id": fact_id,
                "product_id": product_id,
                "kind": resolved["kind"],
                "subject_json": canonical_json(resolved.get("subject", {})),
                "scope_json": canonical_json(resolved.get("scope", {})),
                "source_authority": resolved["source_authority"],
                "source_id": resolved["source_id"],
                "source_revision": resolved["source_revision"],
                "source_content_digest": resolved["source_content_digest"],
                "row_locator": resolved["row_locator"],
                "normalized_row_digest": resolved["normalized_row_digest"],
                "observed_at": format_time(resolved["observed_at"]),
                "fields_json": canonical_json(resolved.get("fields", {})),
                "resolver_id": resolved.get("resolver_id", ""),
                "resolved_at": format_time(resolved.get("resolved_at", now_s)),
                "captured_by": actor.principal_id,
                "captured_at": now_s,
            }
            conn.execute(
                f"INSERT INTO resolved_facts ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
                tuple(row.values()),
            )
            conn.execute("COMMIT")
            return {**row, "subject": resolved.get("subject", {}), "scope": resolved.get("scope", {}), "fields": resolved.get("fields", {}), "replayed": False}
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
            raise

    def _capture_external_fact(self, conn, actor, attempt_id, product_id, kind, resolved, now_s):
        """Durably capture one resolved external fact (idempotent by identity)."""
        if resolved is None:
            return
        # Defense in depth (mirrors capture_resolved_fact): the
        # resolved row must be for this kind/authority and carry no
        # raw/secret-like field keys, or it is never captured.
        if resolved.get("kind") != kind:
            return
        if resolved.get("source_authority") != self._EVIDENCE_SOURCES.get(kind):
            return
        def _scan_keys(value):
            if isinstance(value, dict):
                for kk, vv in value.items():
                    if any(tok in str(kk).lower() for tok in ("raw", "body", "prompt", "log", "secret", "credential", "password")):
                        return False
                    if not _scan_keys(vv):
                        return False
            elif isinstance(value, list):
                return all(_scan_keys(vv) for vv in value)
            return True
        if not _scan_keys(resolved.get("fields", {})):
            return
        try:
            observed_s = format_time(resolved["observed_at"])
        except Exception:
            return
        existing = conn.execute(
            """SELECT * FROM resolved_facts
               WHERE product_id=? AND kind=? AND source_authority=? AND source_id=? AND source_revision=?
                 AND source_content_digest=? AND row_locator=? AND normalized_row_digest=?""",
            (product_id, kind, resolved["source_authority"], resolved["source_id"],
             resolved["source_revision"], resolved["source_content_digest"],
             resolved["row_locator"], resolved["normalized_row_digest"]),
        ).fetchone()
        if existing is not None:
            return
        next_id = conn.execute(
            "SELECT COALESCE(MAX(CAST(substr(fact_id, 6) AS INTEGER)), 0) + 1 FROM resolved_facts"
        ).fetchone()[0]
        subject = {"attempt_id": attempt_id, "product_id": product_id}
        scope = {"product_id": product_id, "attempt_id": attempt_id}
        conn.execute(
            "INSERT INTO resolved_facts (fact_id, product_id, kind, subject_json, scope_json, "
            "source_authority, source_id, source_revision, source_content_digest, row_locator, "
            "normalized_row_digest, observed_at, fields_json, resolver_id, resolved_at, "
            "captured_by, captured_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (f"fact-{next_id}", product_id, kind, canonical_json(subject),
             canonical_json(scope), resolved["source_authority"], resolved["source_id"],
             resolved["source_revision"], resolved["source_content_digest"],
             resolved["row_locator"], resolved["normalized_row_digest"], observed_s,
             canonical_json(resolved["fields"]), resolved.get("resolver_id", ""),
             format_time(resolved.get("resolved_at", now_s)), actor.principal_id, now_s),
        )

    def record_reconciliation_evidence(self, actor, command_id, payload, now, reason=None):
        try:
            self._validate_command_id(command_id)
            self._validate_reason(reason)
            if not isinstance(payload, dict):
                raise InvalidPayload("evidence payload must be an object")
            forbidden = [
                k for k in payload
                if any(token in str(k).lower() for token in ("raw", "body", "prompt", "log", "secret", "credential", "password"))
            ]
            if forbidden:
                raise AdmissionDenied(
                    "raw evidence content is not accepted; scoped references only",
                    reason="evidence_raw_forbidden",
                )
            attempt_id = payload.get("attempt_id")
            kind = payload.get("kind")
            record_id = payload.get("record_id")
            if not (isinstance(attempt_id, str) and attempt_id.strip()):
                raise InvalidPayload("payload.attempt_id must be a non-empty string")
            if kind not in self._EVIDENCE_KINDS:
                raise AdmissionDenied("unknown evidence kind", reason="evidence_kind_invalid")
            if not (isinstance(record_id, str) and record_id.strip()):
                raise AdmissionDenied("evidence record_id is required", reason="evidence_record_missing")
            # P12-RM08-F1 protected attribution: a record claiming a
            # different attempt is cross-attempt reuse, denied here.
            _claimed = payload.get("claimed_attempt_id")
            if _claimed is not None and _claimed != attempt_id:
                raise AdmissionDenied(
                    "evidence claimed_attempt_id does not match attempt",
                    reason="cross_attempt_reuse",
                )
            for field in self._EVIDENCE_INT_FIELDS:
                value = payload.get(field)
                if value is not None and not (
                    isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 2**63 - 1
                ):
                    raise AdmissionDenied(f"evidence field {field} must be a non-negative integer", reason="evidence_malformed")
            for field in self._EVIDENCE_STR_FIELDS:
                value = payload.get(field)
                if value is not None and not (
                    isinstance(value, str) and value.strip() and len(value) <= 512
                ):
                    raise AdmissionDenied(f"evidence field {field} must be a non-empty string up to 512 chars", reason="evidence_malformed")
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        now_s = format_time(now)
        # P12-TB08: resolve external kinds against the host resolver
        # BEFORE taking the write lock (in-memory host lookup here;
        # production resolvers must stay read-only lookups). Failure
        # to resolve never blocks evidence collection: the record is
        # stored, but evaluation stays unresolved without a capture.
        _external_resolved = None
        _external_product = None
        if kind in self._EXTERNAL_EVIDENCE_KINDS:
            _pre = self._conn.execute(
                "SELECT product_id FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if _pre is not None:
                _external_product = _pre["product_id"]
                try:
                    authorize(actor, "record_observation", _external_product, now)
                except StoreError as exc:
                    raise self._deny(actor, command_id, now, exc) from exc
                _scope = {"product_id": _external_product, "attempt_id": attempt_id}
                _candidate = self.resolve_evidence_fact(
                    kind=kind, scope=_scope,
                    reference={"source_id": record_id}, now=now)
                if _candidate.get("status") == "resolved" and isinstance(_candidate.get("fields"), dict):
                    _digest_ok = (
                        _candidate.get("normalized_row_digest")
                        == hashlib.sha256(canonical_json(_candidate["fields"]).encode("utf-8")).hexdigest()
                    )
                    if _digest_ok:
                        _external_resolved = _candidate
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            attempt = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if attempt is None or attempt["product_id"] not in actor.products:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    NotFound(f"attempt {attempt_id} not found"),
                )
            try:
                authorize(actor, "record_observation", attempt["product_id"], now)
            except StoreError as exc:
                conn.execute("ROLLBACK")
                raise self._deny(actor, command_id, now, exc) from exc
            existing = conn.execute(
                "SELECT * FROM reconciliation_evidence WHERE kind = ? AND record_id = ?",
                (kind, record_id),
            ).fetchone()
            digest = payload.get("digest")
            if existing is not None:
                if existing["attempt_id"] != attempt_id:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        AdmissionDenied(
                            "evidence record already used for another attempt",
                            reason="cross_attempt_reuse",
                        ),
                    )
                changed = existing["digest"] != digest or any(
                    existing[field] != payload.get(field)
                    for field in self._EVIDENCE_INT_FIELDS + self._EVIDENCE_STR_FIELDS
                )
                if changed:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        AdmissionDenied(
                            "evidence record already recorded with different content",
                            reason="evidence_conflict",
                        ),
                    )
                self._capture_external_fact(
                    conn, actor, attempt_id, attempt["product_id"], kind,
                    _external_resolved, now_s)
                conn.execute("COMMIT")
                return {**dict(existing), "replayed": True}
            next_ev = conn.execute(
                "SELECT COALESCE(MAX(CAST(substr(evidence_id, 4) AS INTEGER)), 0) + 1"
                " FROM reconciliation_evidence"
            ).fetchone()[0]
            evidence_id = f"ev-{next_ev}"
            values = {
                "evidence_id": evidence_id,
                "attempt_id": attempt_id,
                "kind": kind,
                "record_id": record_id,
                "created_by": actor.principal_id,
                "grant_id": actor.grant_id,
                "created_at": now_s,
            }
            for field in self._EVIDENCE_INT_FIELDS + self._EVIDENCE_STR_FIELDS:
                values[field] = payload.get(field)
            columns = ", ".join(values)
            placeholders = ", ".join("?" for _ in values)
            conn.execute(
                f"INSERT INTO reconciliation_evidence ({columns}) VALUES ({placeholders})",
                tuple(values.values()),
            )
            self._capture_external_fact(
                conn, actor, attempt_id, attempt["product_id"], kind,
                _external_resolved, now_s)
            conn.execute("COMMIT")
            return {**values, "replayed": False}
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise

    def record_reconciliation_correction(self, actor, command_id, payload, now, reason=None):
        """Append-only audited correction of one immutable evidence row.

        References the original evidence_id (never another
        correction), its digest, attempt, independent source, and
        expected chain version. Never overwrites the original and
        never infers missing fields: only supplied overrides change.
        """
        try:
            self._validate_command_id(command_id)
            self._validate_reason(reason)
            if not isinstance(payload, dict):
                raise InvalidPayload("correction payload must be an object")
            forbidden = [
                k for k in payload
                if any(token in str(k).lower() for token in ("raw", "body", "prompt", "log", "secret", "credential", "password"))
            ]
            if forbidden:
                raise AdmissionDenied(
                    "raw evidence content is not accepted; scoped references only",
                    reason="evidence_raw_forbidden",
                )
            attempt_id = payload.get("attempt_id")
            evidence_id = payload.get("evidence_id")
            # P12-AC09: attestation is an independently registered
            # source revision (source_id + revision + digest), not
            # free text. The evidence-token override stays in
            # `source` (optional; validated as a str field below).
            registered_source = payload.get("registered_source")
            registered_revision = payload.get("registered_source_revision")
            registered_digest = payload.get("registered_source_digest")
            original_digest_in = payload.get("original_digest")
            expected_version = payload.get("expected_version")
            if not (isinstance(attempt_id, str) and attempt_id.strip()):
                raise InvalidPayload("payload.attempt_id must be a non-empty string")
            if not (isinstance(evidence_id, str) and evidence_id.strip()):
                raise InvalidPayload("payload.evidence_id must be a non-empty string")
            if not (isinstance(registered_source, str) and registered_source.strip()) or len(registered_source) > 200:
                raise AdmissionDenied("correction registered_source is required", reason="correction_proof_invalid")
            if isinstance(registered_revision, bool) or not isinstance(registered_revision, int) or registered_revision < 1:
                raise AdmissionDenied("correction registered_source_revision must be a positive integer", reason="correction_proof_invalid")
            for _field, _value in (("registered_source_digest", registered_digest), ("original_digest", original_digest_in)):
                if not (isinstance(_value, str) and len(_value) == 64 and all(c in "0123456789abcdef" for c in _value)):
                    raise AdmissionDenied(f"correction {_field} must be 64 lowercase hex chars", reason="correction_proof_invalid")
            if not (isinstance(reason, str) and reason.strip()):
                raise AdmissionDenied(
                    "correction reason is required", reason="correction_reason_required"
                )
            _allowed_keys = {
                "attempt_id", "evidence_id", "expected_version", "source",
                "registered_source", "registered_source_revision",
                "registered_source_digest", "original_digest",
                *self._EVIDENCE_INT_FIELDS, *self._EVIDENCE_STR_FIELDS,
            }
            _unknown_keys = sorted(set(payload) - _allowed_keys)
            if _unknown_keys:
                raise AdmissionDenied(
                    "correction has unknown fields: " + ", ".join(_unknown_keys),
                    reason="evidence_malformed",
                )
            if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
                raise AdmissionDenied("correction expected_version must be a positive integer", reason="evidence_malformed")
            for field in self._EVIDENCE_INT_FIELDS:
                value = payload.get(field)
                if value is not None and not (
                    isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 2**63 - 1
                ):
                    raise AdmissionDenied(f"evidence field {field} must be a non-negative integer", reason="evidence_malformed")
            for field in self._EVIDENCE_STR_FIELDS:
                value = payload.get(field)
                if value is not None and not (
                    isinstance(value, str) and value.strip() and len(value) <= 512
                ):
                    raise AdmissionDenied(f"evidence field {field} must be a non-empty string up to 512 chars", reason="evidence_malformed")
            _claimed = payload.get("claimed_attempt_id")
            if _claimed is not None and _claimed != attempt_id:
                raise AdmissionDenied(
                    "correction claimed_attempt_id does not match attempt",
                    reason="cross_attempt_reuse",
                )
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        # P12-TB09: for external kinds, resolve the independent
        # replacement row before the write lock. The registered-source
        # proof (checked in-tx) attests the document; the resolver row
        # attests the corrected field values themselves. A correction
        # whose fields disagree with the replacement row stays
        # unresolved at evaluation (external_source_mismatch).
        _corr_resolved = None
        _corr_original = self._conn.execute(
            "SELECT * FROM reconciliation_evidence WHERE evidence_id = ?", (evidence_id,)
        ).fetchone()
        if _corr_original is not None and _corr_original["kind"] in self._EXTERNAL_EVIDENCE_KINDS:
            _corr_attempt = self._conn.execute(
                "SELECT product_id FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if _corr_attempt is not None:
                try:
                    authorize(actor, "record_observation", _corr_attempt["product_id"], now)
                except StoreError as exc:
                    raise self._deny(actor, command_id, now, exc) from exc
                _candidate = self.resolve_evidence_fact(
                    kind=_corr_original["kind"],
                    scope={"product_id": _corr_attempt["product_id"], "attempt_id": attempt_id},
                    reference={"source_id": _corr_original["record_id"]}, now=now)
                if _candidate.get("status") == "resolved" and isinstance(_candidate.get("fields"), dict):
                    if _candidate.get("normalized_row_digest") == hashlib.sha256(
                            canonical_json(_candidate["fields"]).encode("utf-8")).hexdigest():
                        _corr_resolved = _candidate
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                row = conn.execute(
                    "SELECT * FROM reconciliation_corrections"
                    " WHERE command_id = ? AND created_by = ?",
                    (command_id, actor.principal_id),
                ).fetchone()
                conn.execute("COMMIT")
                return {**(dict(row) if row else {}), "replayed": True}
            original = conn.execute(
                "SELECT * FROM reconciliation_evidence WHERE evidence_id = ?",
                (evidence_id,),
            ).fetchone()
            if original is None or original["attempt_id"] != attempt_id:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    NotFound(f"evidence {evidence_id} not found for attempt"),
                )
            attempt_row = conn.execute(
                "SELECT product_id, request_id FROM attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            try:
                authorize(actor, "record_observation", attempt_row["product_id"], now)
            except StoreError as exc:
                conn.execute("ROLLBACK")
                raise self._deny(actor, command_id, now, exc) from exc
            chain = conn.execute(
                "SELECT COUNT(*) FROM reconciliation_corrections WHERE evidence_id = ?",
                (evidence_id,),
            ).fetchone()[0]
            current_version = chain + 1  # original evidence is version 1
            new_version = current_version + 1
            if expected_version != current_version:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    StaleVersion(
                        "evidence correction version is stale",
                        current_version=current_version,
                    ),
                )
            # P12-AC09 proof: registered source must be the current
            # revision for the attempt product, digest-bound, an
            # observation authority, and scoped to this product/work.
            _product_id = attempt_row["product_id"]
            _current_max = conn.execute(
                "SELECT COALESCE(MAX(revision), 0) AS rev FROM sources"
                " WHERE product_id = ? AND source_id = ?",
                (_product_id, registered_source),
            ).fetchone()["rev"]
            _src = conn.execute(
                "SELECT * FROM sources WHERE product_id = ? AND source_id = ? AND revision = ?",
                (_product_id, registered_source, registered_revision),
            ).fetchone()
            _scope_ok = _src is not None and (
                (_src["scope_type"] == "product" and _src["scope_id"] == _product_id)
                or (_src["scope_type"] == "work" and _src["scope_id"] == attempt_row["request_id"])
            )
            _effective_ok = True
            if _src is not None and _src["effective_from"]:
                from .freshness import to_epoch as _proof_epoch
                _eff = _proof_epoch(_src["effective_from"])
                _now_epoch = _proof_epoch(now)
                _effective_ok = _eff is None or _now_epoch is None or _eff <= _now_epoch
            if (
                registered_revision != _current_max
                or _src is None
                or _src["digest"] != registered_digest
                or _src["authority_class"] != "observation"
                or not _scope_ok
                or not _effective_ok
            ):
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    AdmissionDenied(
                        "correction proof does not match a current registered observation source for this scope",
                        reason="correction_proof_invalid",
                    ),
                )
            _computed_original_digest = self._evidence_original_digest(original)
            if _computed_original_digest != original_digest_in:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    AdmissionDenied(
                        "correction original_digest does not match the original evidence row",
                        reason="correction_original_digest_mismatch",
                    ),
                )
            # Base snapshot is the chain's latest correction when one
            # exists, so successive corrections accumulate instead of
            # reverting earlier fields to the original row.
            latest_corr = conn.execute(
                "SELECT * FROM reconciliation_corrections WHERE evidence_id = ?"
                " ORDER BY version DESC LIMIT 1",
                (evidence_id,),
            ).fetchone()
            merged = dict(latest_corr) if latest_corr is not None else dict(original)
            if latest_corr is not None:
                # Evidence-token snapshot lives in evidence_source;
                # corrections.source is the attesting registered id.
                _latest_dict = dict(latest_corr)
                if _latest_dict.get("evidence_source") is not None:
                    merged["source"] = _latest_dict.get("evidence_source")
                elif _latest_dict.get("registered_source") is None:
                    merged["source"] = _latest_dict.get("source")  # legacy
                else:
                    merged["source"] = None
            for field in self._EVIDENCE_INT_FIELDS + self._EVIDENCE_STR_FIELDS:
                if payload.get(field) is not None:
                    merged[field] = payload[field]
            next_cr = conn.execute(
                "SELECT COALESCE(MAX(CAST(substr(correction_id, 4) AS INTEGER)), 0) + 1"
                " FROM reconciliation_corrections"
            ).fetchone()[0]
            correction_id = f"cr-{next_cr}"
            values = {
                "correction_id": correction_id,
                "evidence_id": evidence_id,
                "attempt_id": attempt_id,
                "kind": original["kind"],
                "record_id": original["record_id"],
                "version": new_version,
                "source": registered_source,
                "registered_source": registered_source,
                "registered_source_revision": registered_revision,
                "registered_source_digest": registered_digest,
                "evidence_source": merged.get("source"),
                "original_digest": _computed_original_digest,
                "command_id": command_id,
                "reason": reason,
                "created_by": actor.principal_id,
                "grant_id": actor.grant_id,
                "created_at": now_s,
            }
            for field in self._EVIDENCE_INT_FIELDS + self._EVIDENCE_STR_FIELDS:
                if field == "source":
                    continue  # stored as evidence_source above
                values[field] = merged.get(field)
            columns = ", ".join(values)
            placeholders = ", ".join("?" for _ in values)
            conn.execute(
                f"INSERT INTO reconciliation_corrections ({columns}) VALUES ({placeholders})",
                tuple(values.values()),
            )
            sequence = self._append_fact(
                conn, request_id=attempt_row["request_id"], kind="reconciliation_corrected",
                actor=actor, command_id=command_id, digest=digest, before=0,
                after=new_version, reason=reason, now_s=now_s,
                entity_id=correction_id,
            )
            self._ledger_insert(conn, actor, command_id, digest, attempt_row["request_id"], new_version, sequence)
            self._capture_external_fact(
                conn, actor, attempt_id, _product_id, original["kind"],
                _corr_resolved, now_s)
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
            return {**values, "replayed": False}
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise

    def list_reconciliation_corrections(self, attempt_id):
        rows = self._conn.execute(
            "SELECT * FROM reconciliation_corrections WHERE attempt_id = ? ORDER BY version, correction_id",
            (attempt_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def _effective_evidence(self, attempt_id):
        """Originals minus superseded, plus latest correction per chain."""
        originals = self.list_reconciliation_evidence(attempt_id)
        corrections = self.list_reconciliation_corrections(attempt_id)
        latest = {}
        superseded = set()
        for corr in corrections:
            superseded.add(corr["evidence_id"])
            current = latest.get(corr["evidence_id"])
            if current is None or corr["version"] > current["version"]:
                latest[corr["evidence_id"]] = corr
        effective = [r for r in originals if r["evidence_id"] not in superseded]
        for corr in latest.values():
            row = dict(corr)
            row.pop("correction_id", None)
            row.pop("version", None)
            row.pop("reason", None)
            # Evidence token snapshot; legacy corrections (no
            # registered attestation) fall back to `source`, while
            # post-AC09 corrections never leak the attesting id.
            if corr.get("evidence_source") is not None:
                row["source"] = corr.get("evidence_source")
            elif corr.get("registered_source") is None:
                row["source"] = corr.get("source")
            else:
                row["source"] = None
            effective.append(row)
        return effective, corrections

    def list_reconciliation_evidence(self, attempt_id):
        rows = self._conn.execute(
            "SELECT * FROM reconciliation_evidence WHERE attempt_id = ? ORDER BY evidence_id",
            (attempt_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def evaluate_reconciliation(self, attempt_id, evaluated_at):
        """Join the seven records for one attempt (pure read).

        Returns {status, reasons, block_work}. Internal records
        (admission, attempt, latest verification, context link)
        are the authority for their kinds; recorded evidence must
        agree with them digest-for-digest where both exist.
        """
        from .freshness import to_epoch as _to_epoch

        evaluated_epoch = _to_epoch(evaluated_at)
        if evaluated_epoch is None:
            raise InvalidPayload("evaluated_at must be a valid timestamp")
        conn = self._conn
        attempt = conn.execute(
            "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
        ).fetchone()
        if attempt is None:
            raise NotFound(f"attempt {attempt_id} not found")
        admission = conn.execute(
            "SELECT * FROM admissions WHERE admission_id = ?", (attempt["admission_id"],)
        ).fetchone()
        verification = conn.execute(
            "SELECT * FROM verifications WHERE attempt_id = ?"
            " ORDER BY CAST(substr(verification_id, 14) AS INTEGER) DESC LIMIT 1",
            (attempt_id,),
        ).fetchone()
        link = conn.execute(
            "SELECT head_revision FROM context_links WHERE request_id = ?",
            (attempt["request_id"],),
        ).fetchone()
        evidence = {}
        _effective, _corrections = self._effective_evidence(attempt_id)
        for row in _effective:
            evidence.setdefault(row["kind"], []).append(row)

        reasons = []
        for kind in self._EVIDENCE_KINDS:
            records = evidence.get(kind, [])
            if len(records) > 1:
                reasons.append(f"duplicate_record:{kind}")
            if not records:
                reasons.append(f"missing_record:{kind}")
            for _rec in records:
                # P12-RM08-F1: protected attribution. Missing claimed
                # attribution (incl. legacy rows) fails closed;
                # a claim for another attempt is cross-attempt.
                if _rec.get("claimed_attempt_id") is None:
                    reasons.append(f"missing_attribution:{kind}")
                elif _rec.get("claimed_attempt_id") != attempt_id:
                    reasons.append(f"cross_attempt_record:{kind}")
                # P12-AC08: authoritative source binding. Missing
                # (incl. legacy rows) or a different attesting source
                # fails closed; matching attempt ID alone is never
                # sufficient provenance.
                if _rec.get("source") is None:
                    reasons.append(f"missing_source:{kind}")
                elif _rec.get("source") != self._EVIDENCE_SOURCES.get(kind):
                    reasons.append(f"evidence_source_mismatch:{kind}")

        def first(kind):
            records = evidence.get(kind, [])
            return records[0] if records else None

        decision_ev = first("allocist_decision")
        admission_ev = first("admission")
        launch_ev = first("external_launch")
        receipt_ev = first("receipt_report")
        verdict_ev = first("artifact_verdict")
        contextist_ev = first("contextist_record")
        billing_ev = first("billing_line")

        if decision_ev is not None and admission is not None:
            evaluation_row = conn.execute(
                "SELECT decision_digest FROM evaluations WHERE evaluation_id = ?",
                (admission["evaluation_id"],),
            ).fetchone()
            expected_digest = evaluation_row["decision_digest"] if evaluation_row else None
            if decision_ev.get("digest") != expected_digest:
                reasons.append("decision_digest_mismatch")
        if admission_ev is not None and admission is not None:
            if admission_ev.get("record_id") != admission["admission_id"]:
                reasons.append("admission_reference_mismatch")
        if launch_ev is not None and admission is not None:
            # Omitted selector/account fail the join (None != expected),
            # never skip it.
            if launch_ev.get("selector") != admission["selector"]:
                reasons.append("launch_selector_mismatch")
            if launch_ev.get("account") != admission["account"]:
                reasons.append("launch_account_mismatch")
            if launch_ev.get("started_at") is None or launch_ev.get("ended_at") is None or launch_ev["started_at"] > launch_ev["ended_at"]:
                reasons.append("launch_interval_invalid")
        if receipt_ev is not None:
            # Digest/launch/status are required join fields: absent
            # values mismatch instead of skipping the check.
            if receipt_ev.get("digest") != attempt["report_digest"]:
                reasons.append("receipt_digest_mismatch")
            if launch_ev is not None and receipt_ev.get("launch_id") != launch_ev["record_id"]:
                reasons.append("receipt_launch_mismatch")
            if receipt_ev.get("status") != "completed":
                reasons.append("receipt_not_completed")
        if verdict_ev is not None:
            if verification is None:
                reasons.append("verdict_unbacked")
            else:
                if verdict_ev.get("artifact_digest") != verification["tree_digest"]:
                    reasons.append("verdict_artifact_mismatch")
                if verification["result"] != "passed":
                    reasons.append("verdict_not_passed")
        if contextist_ev is not None:
            if link is None:
                reasons.append("contextist_unbacked")
            elif link["head_revision"] and contextist_ev.get("revision") != str(link["head_revision"]):
                reasons.append("contextist_revision_mismatch")
        if billing_ev is not None:
            if admission is not None and billing_ev.get("account") != admission["account"]:
                reasons.append("billing_account_mismatch")
            if admission is not None and billing_ev.get("model") != admission["model"]:
                reasons.append("billing_model_mismatch")
            if billing_ev.get("usage_scope") != "whole_attempt":
                reasons.append("counter_scope_incompatible")
            if billing_ev.get("amount") is None or billing_ev.get("amount") < 0:
                reasons.append("billing_amount_invalid")
            if billing_ev.get("status") != "measured":
                reasons.append("billing_status_not_measured")
            window_start, window_end = billing_ev.get("window_start"), billing_ev.get("window_end")
            if not (
                isinstance(window_start, int) and isinstance(window_end, int) and window_start < window_end
            ):
                reasons.append("billing_window_malformed")
            elif launch_ev is not None and launch_ev.get("started_at") is not None and launch_ev.get("ended_at") is not None:
                if launch_ev["started_at"] < window_start or launch_ev["ended_at"] > window_end:
                    reasons.append("window_conflict")
            reported_at = billing_ev.get("reported_at")
            if not isinstance(reported_at, int) or isinstance(reported_at, bool):
                reasons.append("billing_timing_unknown")
            elif launch_ev is not None and isinstance(launch_ev.get("started_at"), int) and not isinstance(launch_ev.get("started_at"), bool):
                if reported_at < launch_ev["started_at"]:
                    reasons.append("billing_reported_before_launch")
            if isinstance(reported_at, int) and not isinstance(reported_at, bool) and reported_at > evaluated_epoch:
                reasons.append("billing_delayed")

        if billing_ev is not None:
            reservation_row = conn.execute(
                "SELECT unit, state, updated_at FROM allowance_reservations WHERE admission_id = ?",
                (attempt["admission_id"],),
            ).fetchone()
            if (
                reservation_row is not None
                and billing_ev.get("unit") != reservation_row["unit"]
            ):
                reasons.append("unit_incompatible")
        else:
            reservation_row = conn.execute(
                "SELECT unit, state, updated_at FROM allowance_reservations WHERE admission_id = ?",
                (attempt["admission_id"],),
            ).fetchone()
        # P12-TB08: external kinds must agree with an independently
        # captured host-resolver row for this attempt. Source text
        # and claimed IDs alone never match; a missing capture is
        # unresolved and a field disagreement is a mismatch. Either
        # way nothing settles and the reservation is preserved.
        for kind in self._EXTERNAL_EVIDENCE_KINDS:
            rec = first(kind)
            if rec is None:
                continue
            # P12-TB09: corrected external records are compared
            # exactly against a captured replacement row for their
            # effective fields; the registered-source proof alone
            # (correction_proof_invalid evaluated below) is never
            # sufficient to settle a corrected amount/field.
            captures = conn.execute(
                "SELECT * FROM resolved_facts WHERE kind = ? AND source_authority = ? AND source_id = ?",
                (kind, self._EVIDENCE_SOURCES.get(kind), rec.get("record_id")),
            ).fetchall()
            attempt_captures = []
            for cap in captures:
                try:
                    subject = json.loads(cap["subject_json"] or "{}")
                except Exception:
                    subject = {}
                if subject.get("attempt_id") == attempt_id:
                    attempt_captures.append(cap)
            if not attempt_captures:
                reasons.append(f"external_source_unresolved:{kind}")
                continue
            decision_fields = self._EXTERNAL_DECISION_FIELDS[kind]
            matched = False
            for cap in attempt_captures:
                try:
                    fields = json.loads(cap["fields_json"] or "{}")
                except Exception:
                    fields = {}
                if not isinstance(fields, dict):
                    continue
                if all(f in fields and fields.get(f) == rec.get(f) for f in decision_fields):
                    matched = True
                    break
            if not matched:
                reasons.append(f"external_source_mismatch:{kind}")
        # P12-AC09: a corrected chain is eligible only when its
        # latest correction carries a verified registered-source
        # proof (pinned revision re-checked against the registry).
        _latest_corr_by_chain = {}
        for _corr in _corrections:
            _cur = _latest_corr_by_chain.get(_corr["evidence_id"])
            if _cur is None or _corr["version"] > _cur["version"]:
                _latest_corr_by_chain[_corr["evidence_id"]] = _corr
        for _corr in _latest_corr_by_chain.values():
            if not self._correction_proof_valid(_corr, attempt):
                reasons.append(f"correction_proof_invalid:{_corr['kind']}")
        if _corrections and reservation_row is not None and reservation_row["state"] == "settled":
            # P12-RM08-F2: corrections landing at/after settlement
            # against an already-settled reservation need explicit
            # disposition (#105), never a silent second charge.
            # Corrections that were part of the settled evaluation
            # (strictly before settlement) do not re-hold it.
            from .freshness import to_epoch as _corr_epoch

            _settled_epoch = _corr_epoch(reservation_row["updated_at"])
            def _after_settlement(c):
                created = _corr_epoch(c.get("created_at"))
                return _settled_epoch is None or created is None or created >= _settled_epoch

            if any(_after_settlement(c) for c in _corrections):
                reasons.append("settled_correction_pending_disposition")
        status = "matched" if not reasons else "unresolved"
        if status == "unresolved" and reservation_row is not None and reservation_row["state"] == "settled":
            reasons.append("settled_reservation_unresolved")
        return {"status": status, "reasons": reasons, "block_work": status != "matched"}

    def latest_reconciliation_result(self, attempt_id):
        row = self._conn.execute(
            "SELECT * FROM reconciliation_results WHERE attempt_id = ?"
            " ORDER BY CAST(substr(result_id, 5) AS INTEGER) DESC LIMIT 1",
            (attempt_id,),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["reasons"] = json.loads(row["reasons_json"])
        return result

    def record_reconciliation_result(self, actor, attempt_id, status, reasons, now):
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            next_rec = conn.execute(
                "SELECT COALESCE(MAX(CAST(substr(result_id, 5) AS INTEGER)), 0) + 1"
                " FROM reconciliation_results"
            ).fetchone()[0]
            result_id = f"rec-{next_rec}"
            conn.execute(
                "INSERT INTO reconciliation_results (result_id, attempt_id, status,"
                " reasons_json, created_by, grant_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (result_id, attempt_id, status, json.dumps(list(reasons)), actor.principal_id, actor.grant_id, now_s),
            )
            # P12-AC10: result publication is a write boundary;
            # interruption before commit rolls back the whole tx.
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
            return {"result_id": result_id, "attempt_id": attempt_id, "status": status, "reasons": list(reasons)}
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise

    def set_pause(self, actor, command_id, payload, now, reason=None, expected_head_sequence=None):
        try:
            self._validate_command_id(command_id)
            self._validate_reason(reason)
            if not isinstance(payload, dict):
                raise InvalidPayload("payload must be an object")
            if not (isinstance(payload.get("product_id"), str) and payload["product_id"].strip()):
                raise InvalidPayload("payload.product_id must be a non-empty string")
            if not isinstance(payload.get("paused"), bool):
                raise InvalidPayload("payload.paused must be a boolean")
            authorize(actor, "set_pause", payload["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                outcome = {
                    "product_id": payload["product_id"],
                    "paused": payload["paused"],
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            if expected_head_sequence is not None:
                current_head = conn.execute(
                    "SELECT COALESCE(MAX(sequence), 0) AS seq FROM facts"
                ).fetchone()["seq"]
                if expected_head_sequence != current_head:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        StaleVersion(
                            f"stale view: head sequence {current_head}, "
                            f"expected {expected_head_sequence}",
                            current_version=current_head,
                        ),
                    )
            conn.execute(
                "INSERT INTO pauses (product_id, paused, updated_by, updated_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(product_id) DO UPDATE SET paused = excluded.paused,"
                " updated_by = excluded.updated_by, updated_at = excluded.updated_at",
                (payload["product_id"], 1 if payload["paused"] else 0, actor.principal_id, now_s),
            )
            sequence = self._append_fact(
                conn, request_id=payload["product_id"],
                kind="pause_set" if payload["paused"] else "pause_cleared",
                actor=actor, command_id=command_id, digest=digest, before=0, after=0,
                reason=reason, now_s=now_s, entity_id=payload["product_id"],
            )
            self._ledger_insert(
                conn, actor, command_id, digest, payload["product_id"],
                1 if payload["paused"] else 0, sequence,
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "product_id": payload["product_id"],
            "paused": payload["paused"],
            "sequence": sequence,
            "replayed": False,
        }

    # -- Allowance threshold latches (P12-RM05) -------------------------
    # A pause_on_threshold policy latches (allowance_key, window)
    # the first time projected consumption reaches the threshold.
    # The latch persists across restarts and smaller requests
    # until an authorized resume clears every latched window for
    # the key. Warning-only policies never latch. Latch writes
    # happen only inside admission/dispatch/settle transactions
    # (serialized), never on reads.

    def _latch_active(self, conn, allowance_key, window_key):
        row = conn.execute(
            "SELECT 1 FROM allowance_latches WHERE allowance_key = ? AND window_key = ?",
            (allowance_key, window_key),
        ).fetchone()
        return row is not None

    def _ensure_latch_bindings_table(self, conn=None):
        c = conn or self._conn
        c.execute(
            "CREATE TABLE IF NOT EXISTS allowance_latch_bindings ("
            " allowance_key TEXT NOT NULL,"
            " window_key TEXT NOT NULL,"
            " product_id TEXT,"
            " policy_revision_digest TEXT,"
            " scope_id TEXT,"
            " period_key TEXT,"
            " generation INTEGER,"
            " binding TEXT,"
            " latched_at TEXT NOT NULL,"
            " latched_by TEXT NOT NULL,"
            " PRIMARY KEY (allowance_key, window_key))"
        )

    def _resolve_latch_origin(self, conn, allowance_key, window_key, product_id=None, *, admission_id=None):
        """Resolve authoritative latch origin metadata from plan/reservation context.

        Returns dict with policy_revision_digest/scope_id/period_key/product_id.
        Missing fields remain None (caller must not mark as verifiably bound).
        """
        origin = {
            "product_id": product_id,
            "policy_revision_digest": None,
            "scope_id": None,
            "period_key": window_key,
        }
        row = None
        if admission_id is not None:
            row = conn.execute(
                "SELECT a.product_id AS product_id, p.allowance_policy_digest AS policy_revision_digest, p.allowance_policy_json AS policy_json "
                "FROM admissions a JOIN plans p ON p.plan_id = a.plan_id WHERE a.admission_id = ?",
                (admission_id,),
            ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT a.product_id AS product_id, p.allowance_policy_digest AS policy_revision_digest, p.allowance_policy_json AS policy_json "
                "FROM allowance_reservations r "
                "JOIN admissions a ON a.admission_id = r.admission_id "
                "JOIN plans p ON p.plan_id = a.plan_id "
                "WHERE r.allowance_key = ? AND r.window_key = ? "
                "ORDER BY r.created_at DESC LIMIT 1",
                (allowance_key, window_key),
            ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT a.product_id AS product_id, p.allowance_policy_digest AS policy_revision_digest, p.allowance_policy_json AS policy_json "
                "FROM allowance_reservations r "
                "JOIN admissions a ON a.admission_id = r.admission_id "
                "JOIN plans p ON p.plan_id = a.plan_id "
                "WHERE r.allowance_key = ? "
                "ORDER BY r.created_at DESC LIMIT 1",
                (allowance_key,),
            ).fetchone()
        if row is not None:
            if row["product_id"] and not origin["product_id"]:
                origin["product_id"] = row["product_id"]
            digest = row["policy_revision_digest"]
            if isinstance(digest, str) and digest.strip():
                origin["policy_revision_digest"] = digest
            policy_json = row["policy_json"]
            if isinstance(policy_json, str) and policy_json.strip():
                try:
                    policy = json.loads(policy_json)
                except Exception:
                    policy = None
                if isinstance(policy, dict):
                    scope = policy.get("scope_id")
                    if isinstance(scope, str) and scope.strip():
                        origin["scope_id"] = scope
        return origin

    def _set_latch(self, conn, allowance_key, window_key, actor, now_s, product_id=None,
                   *, policy_revision_digest=None, scope_id=None, period_key=None,
                   generation=None, binding=None, admission_id=None):
        if period_key is None:
            period_key = window_key
        resolved = self._resolve_latch_origin(conn, allowance_key, window_key, product_id, admission_id=admission_id)
        if product_id is None:
            product_id = resolved["product_id"]
        if policy_revision_digest is None:
            policy_revision_digest = resolved["policy_revision_digest"]
        if scope_id is None:
            scope_id = resolved["scope_id"]
        # Never invent a verifiable policy origin (B2). Missing policy revision
        # or pool/scope means the latch is preserved as unbound legacy.
        if not (isinstance(policy_revision_digest, str) and policy_revision_digest.strip()) or policy_revision_digest == "unresolved":
            binding = None
            policy_revision_digest = None
        if not (isinstance(scope_id, str) and scope_id.strip()):
            binding = None
            scope_id = None
        if not (isinstance(period_key, str) and period_key.strip()):
            binding = None
            period_key = window_key
        if binding is None:
            generation = None
        elif generation is None:
            generation = 0
        if binding is not None and binding != "bound_v1":
            binding = None
            generation = None
        conn.execute(
            "INSERT INTO allowance_latches (allowance_key, window_key, product_id, latched_at, latched_by)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT(allowance_key, window_key) DO NOTHING",
            (allowance_key, window_key, product_id, now_s, actor.principal_id),
        )
        # TB06: record protected origin metadata in side table so legacy
        # 5-column latch rows remain schema-compatible.
        self._ensure_latch_bindings_table(conn)
        conn.execute(
            "INSERT INTO allowance_latch_bindings ("
            "allowance_key, window_key, product_id, policy_revision_digest, scope_id,"
            " period_key, generation, binding, latched_at, latched_by)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(allowance_key, window_key) DO NOTHING",
            (allowance_key, window_key, product_id, policy_revision_digest, scope_id,
             period_key, generation, binding, now_s, actor.principal_id),
        )

    def latch_allowance_window(self, allowance_key, window_key, actor, now, product_id=None,
                               *, policy_revision_digest=None, scope_id=None, period_key=None,
                               generation=0, binding="bound_v1", admission_id=None):
        """Durably latch one (key, window) in its own transaction."""
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            self._set_latch(conn, allowance_key, window_key, actor, now_s, product_id=product_id,
                            policy_revision_digest=policy_revision_digest, scope_id=scope_id,
                            period_key=period_key, generation=generation, binding=binding,
                            admission_id=admission_id)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise

    def latched_windows(self, allowance_key):
        return {
            row["window_key"]
            for row in self._conn.execute(
                "SELECT window_key FROM allowance_latches WHERE allowance_key = ?",
                (allowance_key,),
            ).fetchall()
        }

    def list_allowance_latches(self, allowance_key):
        return [
            dict(row)
            for row in self._conn.execute(
                "SELECT * FROM allowance_latches WHERE allowance_key = ? ORDER BY window_key",
                (allowance_key,),
            ).fetchall()
        ]

    def repair_allowance_latch(self, actor, command_id, payload, now, reason=None):
        """Explicit audited repair path for legacy/unbound latch rows.

        Records repair metadata in history and may bind verified origin
        metadata to the existing latch row so a subsequent authorized
        resume can revalidate and clear it. Never clears the latch,
        never reauthorizes automatically, and never starts work.
        """
        def _deny_now(exc):
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            return self._deny(actor, audit_id, now, exc)
        try:
            self._validate_command_id(command_id)
            if not isinstance(payload, dict):
                raise InvalidPayload("payload must be an object")
            allowance_key = payload.get("allowance_key")
            window_key = payload.get("window_key")
            for name, value in (("allowance_key", allowance_key), ("window_key", window_key)):
                if not isinstance(value, str) or not value.strip():
                    raise InvalidPayload(f"{name} is required")
            if not (isinstance(reason, str) and reason.strip()):
                raise AdmissionDenied("latch repair requires an auditable reason", reason="latch_repair_reason_missing")
            authorize(actor, "set_pause", None, now)
        except StoreError as exc:
            raise _deny_now(exc) from exc
        digest = payload_digest({**payload, "reason": reason}, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            scoped_products = {
                row["product_id"]
                for row in conn.execute(
                    "SELECT DISTINCT product_id FROM allowance_latches WHERE allowance_key = ? AND product_id IS NOT NULL",
                    (allowance_key,),
                ).fetchall()
            }
            scoped_products |= {
                row["product_id"]
                for row in conn.execute(
                    "SELECT DISTINCT product_id FROM allowance_latch_bindings WHERE allowance_key = ? AND product_id IS NOT NULL",
                    (allowance_key,),
                ).fetchall()
            }
            for scoped in scoped_products:
                if scoped not in actor.products:
                    conn.execute("ROLLBACK")
                    raise _deny_now(Forbidden(f"grant {actor.grant_id} is not scoped to product {scoped!r}"))
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                conn.execute("COMMIT")
                return {"allowance_key": allowance_key, "window_key": window_key, "repaired": False, "replayed": True, "sequence": seen["outcome_sequence"]}
            row = conn.execute(
                "SELECT * FROM allowance_latches WHERE allowance_key=? AND window_key=?",
                (allowance_key, window_key),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                raise _deny_now(NotFound("latch not found"))
            # Bind verified origin metadata when resolvable; never clear latch,
            # never reauthorize automatically, never start work.
            self._ensure_latch_bindings_table(conn)
            resolved = self._resolve_latch_origin(conn, allowance_key, window_key, row["product_id"])
            policy_revision_digest = payload.get("policy_revision_digest") or resolved["policy_revision_digest"]
            scope_id = payload.get("scope_id") or resolved["scope_id"]
            period_key = payload.get("period_key") or window_key
            product_id = row["product_id"] or resolved["product_id"]
            if isinstance(product_id, str) and product_id.strip() and product_id not in actor.products:
                conn.execute("ROLLBACK")
                raise _deny_now(Forbidden(f"grant {actor.grant_id} is not scoped to product {product_id!r}"))
            # Fallback: latest approved plan for same product+allowance key.
            # If product is unknown (migrated NULL-product latch), search by
            # allowance key across approved plans scoped to actor products.
            if not (isinstance(policy_revision_digest, str) and policy_revision_digest.strip()) or not (isinstance(scope_id, str) and scope_id.strip()) or not (isinstance(product_id, str) and product_id.strip()):
                if product_id:
                    plan_rows = conn.execute(
                        "SELECT * FROM plans WHERE product_id = ? AND allowance_policy_digest IS NOT NULL ORDER BY revision DESC",
                        (product_id,),
                    ).fetchall()
                else:
                    plan_rows = conn.execute(
                        "SELECT * FROM plans WHERE allowance_policy_digest IS NOT NULL ORDER BY revision DESC",
                    ).fetchall()
                candidates = []
                for pr in plan_rows:
                    try:
                        status = self._plan_status(conn, pr)
                    except Exception:
                        status = None
                    if status != "approved":
                        continue
                    pj = pr["allowance_policy_json"] if "allowance_policy_json" in pr.keys() else None
                    if not isinstance(pj, str) or not pj.strip():
                        continue
                    try:
                        pol = json.loads(pj)
                    except Exception:
                        continue
                    if not isinstance(pol, dict) or pol.get("allowance_key") != allowance_key:
                        continue
                    plan_product = pr["product_id"] if "product_id" in pr.keys() else None
                    if not (isinstance(plan_product, str) and plan_product.strip()):
                        continue
                    if plan_product not in actor.products:
                        continue
                    candidates.append((pr, pol, plan_product))
                if len(candidates) > 1:
                    candidate_products = {c[2] for c in candidates}
                    candidate_digests = {c[0]["allowance_policy_digest"] for c in candidates}
                    candidate_scopes = {c[1].get("scope_id") for c in candidates}
                    if len(candidate_products) > 1 or len(candidate_digests) > 1 or len(candidate_scopes) > 1:
                        conn.execute("ROLLBACK")
                        raise _deny_now(AdmissionDenied(
                            "latch repair origin is ambiguous across approved plans",
                            reason="ambiguous_historical_latch",
                        ))
                if candidates:
                    pr, pol, plan_product = candidates[0]
                    if not (isinstance(product_id, str) and product_id.strip()):
                        product_id = plan_product
                    if not (isinstance(policy_revision_digest, str) and policy_revision_digest.strip()):
                        policy_revision_digest = pr["allowance_policy_digest"]
                    if not (isinstance(scope_id, str) and scope_id.strip()):
                        scope_id = pol.get("scope_id")
            # Enforce scope before writing any binding/latch mutation.
            if isinstance(product_id, str) and product_id.strip() and product_id not in actor.products:
                conn.execute("ROLLBACK")
                raise _deny_now(Forbidden(f"grant {actor.grant_id} is not scoped to product {product_id!r}"))
            binding = "bound_v1"
            if not (isinstance(policy_revision_digest, str) and policy_revision_digest.strip()) or policy_revision_digest == "unresolved":
                binding = None
                policy_revision_digest = None
            if not (isinstance(scope_id, str) and scope_id.strip()):
                binding = None
                scope_id = None
            if not (isinstance(product_id, str) and product_id.strip()):
                binding = None
                product_id = None
            generation = 0 if binding == "bound_v1" else None
            sequence = self._next_fact_seq(conn)
            if binding != "bound_v1":
                # Do not overwrite/misreport: record audit but report not repaired.
                fact_sequence = self._append_fact(
                    conn, request_id=allowance_key, kind="allowance_latch_repair_recorded",
                    actor=actor, command_id=command_id, digest=digest, before=0, after=0,
                    reason=reason, now_s=now_s, entity_id=window_key,
                )
                if fact_sequence != sequence:
                    raise StoreError("internal latch repair sequence mismatch")
                self._ledger_insert(conn, actor, command_id, digest, allowance_key, 0, sequence)
                self._fault_hook("before_commit")
                conn.execute("COMMIT")
                return {"allowance_key": allowance_key, "window_key": window_key, "repaired": False, "replayed": False, "sequence": sequence, "binding": None, "reason": "unverifiable_origin"}
            if row["product_id"] is None:
                conn.execute(
                    "UPDATE allowance_latches SET product_id=? WHERE allowance_key=? AND window_key=? AND product_id IS NULL",
                    (product_id, allowance_key, window_key),
                )
            conn.execute(
                "INSERT INTO allowance_latch_bindings (allowance_key, window_key, product_id, policy_revision_digest, scope_id, period_key, generation, binding, latched_at, latched_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(allowance_key, window_key) DO UPDATE SET "
                "product_id=excluded.product_id, policy_revision_digest=excluded.policy_revision_digest, scope_id=excluded.scope_id, "
                "period_key=excluded.period_key, generation=excluded.generation, binding=excluded.binding, "
                "latched_at=excluded.latched_at, latched_by=excluded.latched_by",
                (allowance_key, window_key, product_id, policy_revision_digest, scope_id, period_key, generation, binding, now_s, actor.principal_id),
            )
            fact_sequence = self._append_fact(
                conn, request_id=allowance_key, kind="allowance_latch_repair_recorded",
                actor=actor, command_id=command_id, digest=digest, before=0, after=0,
                reason=reason, now_s=now_s, entity_id=window_key,
            )
            if fact_sequence != sequence:
                raise StoreError("internal latch repair sequence mismatch")
            self._ledger_insert(conn, actor, command_id, digest, allowance_key, 0, sequence)
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
            return {"allowance_key": allowance_key, "window_key": window_key, "repaired": True, "replayed": False, "sequence": sequence, "binding": binding}
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise

    def resume_allowance(self, actor, command_id, allowance_key, now, reason=None):
        """Clear latched pauses for one allowance key (owner-authorized).

        Authority is the `set_pause` operation. When existing
        latches carry a product scope, the actor must be scoped
        to every latched product (legacy product-less latches
        require only the operation). The reason is bound into
        the command digest. Resume only clears latches: it
        never creates a retry, clears product pauses, or
        overrides hard limits — admission/dispatch revalidate.
        """
        def _deny_now(exc):
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            return self._deny(actor, audit_id, now, exc)

        try:
            self._validate_command_id(command_id)
            self._validate_reason(reason)
            if not (isinstance(allowance_key, str) and allowance_key.strip()):
                raise InvalidPayload("allowance_key is required")
            if not (isinstance(reason, str) and reason.strip()):
                raise AdmissionDenied(
                    "allowance resume requires an auditable reason",
                    reason="allowance_resume_reason_missing",
                )
            authorize(actor, "set_pause", None, now)
        except StoreError as exc:
            raise _deny_now(exc) from exc
        digest = payload_digest({"allowance_key": allowance_key, "reason": reason}, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Product-scope revalidation INSIDE the transaction
            # (no TOCTOU window for concurrent latches).
            # P12-RM05-F: resume authority is bound to the pool scope:
            # every product with latched windows or reservations on
            # this allowance key must be within the actor's products.
            scoped_products = {
                row["product_id"]
                for row in conn.execute(
                    "SELECT DISTINCT product_id FROM allowance_latches"
                    " WHERE allowance_key = ? AND product_id IS NOT NULL",
                    (allowance_key,),
                ).fetchall()
            } | {
                row["product_id"]
                for row in conn.execute(
                    "SELECT DISTINCT a.product_id FROM allowance_reservations r"
                    " JOIN admissions a ON a.admission_id = r.admission_id"
                    " WHERE r.allowance_key = ?",
                    (allowance_key,),
                ).fetchall()
            } | {
                row["product_id"]
                for row in conn.execute(
                    "SELECT DISTINCT product_id FROM allowance_latch_bindings"
                    " WHERE allowance_key = ? AND product_id IS NOT NULL",
                    (allowance_key,),
                ).fetchall()
            }
            for scoped in scoped_products:
                if scoped not in actor.products:
                    conn.execute("ROLLBACK")
                    raise _deny_now(Forbidden(
                        f"grant {actor.grant_id} is not scoped to product {scoped!r}"
                    ))
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                # Original cleared set is not persisted; replay
                # reports the sequence and empty cleared state.
                conn.execute("COMMIT")
                return {
                    "allowance_key": allowance_key,
                    "cleared": [],
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
            retained_unknown = conn.execute(
                "SELECT COUNT(*) FROM allowance_reservations"
                " WHERE allowance_key = ? AND state = 'retained_unknown'",
                (allowance_key,),
            ).fetchone()[0]
            if retained_unknown:
                conn.execute("ROLLBACK")
                raise _deny_now(AdmissionDenied(
                    "allowance resume blocked by retained unknown exposure",
                    reason="unknown_effects_outstanding",
                ))
            blocking = self._resume_blocking_reason(conn, allowance_key, now)
            if blocking is not None:
                conn.execute("ROLLBACK")
                raise _deny_now(AdmissionDenied(
                    f"allowance resume blocked: {blocking}",
                    reason=blocking,
                ))

            self._ensure_latch_bindings_table(conn)
            from .freshness import to_epoch as _to_epoch
            rows = conn.execute(
                "SELECT l.window_key, b.binding, b.policy_revision_digest, b.scope_id,"
                " b.period_key, b.generation, l.product_id AS latch_product_id, b.product_id AS binding_product_id,"
                " COALESCE(l.product_id, b.product_id) AS product_id"
                " FROM allowance_latches l"
                " LEFT JOIN allowance_latch_bindings b"
                "   ON b.allowance_key = l.allowance_key AND b.window_key = l.window_key"
                " WHERE l.allowance_key = ? ORDER BY l.window_key",
                (allowance_key,),
            ).fetchall()
            # TB06: unbound/legacy latches (missing origin binding metadata)
            # are preserved and never auto-cleared/re-authorized.
            def _bound(row):
                b = row["binding"]
                if b is None:
                    return False
                # Verifiable only when required origin metadata is present.
                if b != "bound_v1":
                    return False
                for field in ("period_key", "product_id"):
                    v = row[field]
                    if not isinstance(v, str) or not v.strip():
                        return False
                # policy revision/pool-scope metadata must be present when recorded;
                # legacy/unrecorded metadata is treated as unbound.
                pr = row["policy_revision_digest"]
                if not isinstance(pr, str) or not pr.strip():
                    return False
                gen = row["generation"]
                if not isinstance(gen, int) or isinstance(gen, bool) or gen < 0:
                    return False
                return True

            def _latch_origin_problem(row):
                # Returns stable reason when a bound-looking row cannot be
                # safely cleared under current authoritative state.
                if row["binding"] is None:
                    return "unbound_legacy_latch"
                if not _bound(row):
                    return "unbound_legacy_latch"
                # Period/window must still be current for this latch origin.
                period = row["period_key"]
                if period != row["window_key"]:
                    return "ambiguous_historical_latch"
                # Parse start:end window keys (fixed/rolling). Other keys
                # (e.g. fixed_request_count) have no time bounds here.
                if isinstance(period, str) and ":" in period:
                    parts = period.split(":")
                    if len(parts) == 2:
                        try:
                            start, end = int(parts[0]), int(parts[1])
                        except ValueError:
                            start = end = None
                        if start is not None and end is not None:
                            epoch_now = _to_epoch(now)
                            if epoch_now is not None and not (start <= epoch_now < end):
                                return "window_expired"
                # Stale/replayed generation: keep only the latest bound generation
                # for this allowance/window.
                latest = conn.execute(
                    "SELECT MAX(generation) AS g FROM allowance_latch_bindings"
                    " WHERE allowance_key=? AND window_key=? AND binding IS NOT NULL",
                    (allowance_key, row["window_key"]),
                ).fetchone()
                if latest and latest["g"] is not None and row["generation"] != latest["g"]:
                    return "stale_latch_generation"
                # Policy replacement / ambiguity: reservations for the same
                # allowance+window must agree on the recorded policy revision.
                res_rows = conn.execute(
                    "SELECT r.admission_id, r.budget_digest, p.allowance_policy_digest AS policy_revision_digest, p.allowance_policy_json AS policy_json "
                    "FROM allowance_reservations r "
                    "LEFT JOIN admissions a ON a.admission_id = r.admission_id "
                    "LEFT JOIN plans p ON p.plan_id = a.plan_id "
                    "WHERE r.allowance_key=? AND r.window_key=? AND r.state IN ('outstanding','retained_unknown')",
                    (allowance_key, row["window_key"]),
                ).fetchall()
                if res_rows:
                    digests = set()
                    scopes = set()
                    for r in res_rows:
                        d = r["policy_revision_digest"] or r["budget_digest"]
                        if isinstance(d, str) and d:
                            digests.add(d)
                        pj = r["policy_json"]
                        if isinstance(pj, str) and pj.strip():
                            try:
                                pol = json.loads(pj)
                            except Exception:
                                pol = None
                            if isinstance(pol, dict) and isinstance(pol.get("scope_id"), str):
                                scopes.add(pol["scope_id"])
                    if len(digests) > 1 or len(scopes) > 1:
                        return "ambiguous_historical_latch"
                    if digests:
                        digest = next(iter(digests))
                        if row["policy_revision_digest"] and digest != row["policy_revision_digest"]:
                            return "policy_replaced"
                    if scopes and row["scope_id"] not in scopes:
                        return "policy_replaced"
                # Revalidate against current approved policy revision for this
                # pool/scope when it can be determined from plans.
                plan_rows = conn.execute(
                    "SELECT * FROM plans WHERE product_id = ? AND allowance_policy_digest IS NOT NULL ORDER BY revision DESC",
                    (row["product_id"],),
                ).fetchall()
                current_digest = None
                current_scope = None
                for pr in plan_rows:
                    try:
                        status = self._plan_status(conn, pr)
                    except Exception:
                        status = None
                    if status != "approved":
                        continue
                    pj = pr["allowance_policy_json"] if "allowance_policy_json" in pr.keys() else None
                    if not isinstance(pj, str) or not pj.strip():
                        continue
                    try:
                        pol = json.loads(pj)
                    except Exception:
                        continue
                    if not isinstance(pol, dict):
                        continue
                    if pol.get("allowance_key") != allowance_key:
                        continue
                    current_scope = pol.get("scope_id")
                    current_digest = pr["allowance_policy_digest"]
                    break
                if current_digest and row["policy_revision_digest"] and current_digest != row["policy_revision_digest"]:
                    return "policy_replaced"
                if current_scope and row["scope_id"] and current_scope != row["scope_id"]:
                    return "policy_replaced"
                # Independent stop remains (product pause) - do not clear it; but
                # latch resume itself should still be able to clear the latch?
                # AC3 says "independent stops... Preserve history"; independent
                # product pauses are preserved because resume never touches pauses.
                return None

            cleared = []
            preserved = []
            for row in rows:
                if not _bound(row):
                    preserved.append({"window_key": row["window_key"], "reason": "unbound_legacy_latch"})
                    continue
                problem = _latch_origin_problem(row)
                if problem is None:
                    cleared.append(row["window_key"])
                else:
                    preserved.append({"window_key": row["window_key"], "reason": problem})
            if cleared:
                marks = ",".join("?" for _ in cleared)
                params = [allowance_key, *cleared]
                conn.execute(
                    f"DELETE FROM allowance_latch_bindings WHERE allowance_key = ? AND window_key IN ({marks})",
                    params,
                )
                conn.execute(
                    f"DELETE FROM allowance_latches WHERE allowance_key = ? AND window_key IN ({marks})",
                    params,
                )
            sequence = self._next_fact_seq(conn)
            fact_sequence = self._append_fact(
                conn, request_id=allowance_key, kind="allowance_resumed",
                actor=actor, command_id=command_id, digest=digest, before=0, after=0,
                reason=reason, now_s=now_s, entity_id=allowance_key,
            )
            if fact_sequence != sequence:
                raise StoreError("internal resume sequence mismatch")
            self._ledger_insert(conn, actor, command_id, digest, allowance_key, len(cleared), sequence)
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
            return {
                "allowance_key": allowance_key,
                "cleared": cleared,
                "preserved": preserved,
                "sequence": sequence,
                "replayed": False,
            }
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise

    def admission_by_sequence(self, sequence):
        """Host-internal lookup by fact sequence (replay discrimination)."""
        row = self._conn.execute(
            "SELECT * FROM admissions WHERE admission_id = ?", (f"adm-{sequence}",)
        ).fetchone()
        return dict(row) if row is not None else None

    def evaluation_by_sequence(self, sequence):
        """Host-internal lookup by fact sequence (replay discrimination)."""
        row = self._conn.execute(
            "SELECT * FROM evaluations WHERE evaluation_id = ?", (f"eval-{sequence}",)
        ).fetchone()
        return dict(row) if row is not None else None

    def is_paused(self, product_id):
        """Host-internal pause read (no actor scope; callers authorize)."""
        row = self._conn.execute(
            "SELECT paused FROM pauses WHERE product_id = ?", (product_id,)
        ).fetchone()
        return bool(row and row["paused"])

    def get_admission(self, actor, admission_id, now):
        try:
            authorize(actor, "read_request", None, now)
        except StoreError as exc:
            raise self._deny(actor, f"admission:{admission_id}", now, exc) from exc
        row = self._conn.execute(
            "SELECT * FROM admissions WHERE admission_id = ?", (admission_id,)
        ).fetchone()
        if row is None or row["product_id"] not in actor.products:
            raise self._deny(
                actor, f"admission:{admission_id}", now,
                NotFound(f"admission {admission_id} not found"),
            )
        return dict(row)

    def get_evaluation(self, actor, evaluation_id, now):
        try:
            authorize(actor, "read_request", None, now)
        except StoreError as exc:
            raise self._deny(actor, f"evaluation:{evaluation_id}", now, exc) from exc
        row = self._conn.execute(
            "SELECT * FROM evaluations WHERE evaluation_id = ?", (evaluation_id,)
        ).fetchone()
        if row is None or row["product_id"] not in actor.products:
            raise self._deny(
                actor, f"evaluation:{evaluation_id}", now,
                NotFound(f"evaluation {evaluation_id} not found"),
            )
        result = dict(row)
        result["reason_refs"] = json.loads(row["reason_refs_json"])
        del result["reason_refs_json"]
        return result

    def find_admission_by_work(self, plan_id, work_id):
        """Host-internal lookup (no actor scope; callers authorize)."""
        row = self._conn.execute(
            "SELECT * FROM admissions WHERE plan_id = ? AND work_id = ?"
            " ORDER BY CAST(substr(admission_id, 5) AS INTEGER) DESC LIMIT 1",
            (plan_id, work_id),
        ).fetchone()
        return dict(row) if row is not None else None

    def list_evaluations(self, actor, request_id, now):
        self.get_request(actor, request_id, now)
        rows = self._conn.execute(
            "SELECT * FROM evaluations WHERE request_id = ?"
            " ORDER BY CAST(substr(evaluation_id, 6) AS INTEGER)",
            (request_id,),
        ).fetchall()
        results = []
        for row in rows:
            entry = dict(row)
            entry["reason_refs"] = json.loads(row["reason_refs_json"])
            del entry["reason_refs_json"]
            results.append(entry)
        return results

    # -- isolated execution attempts (P06) --------------------------------------

    def create_attempt_prepared(self, actor, command_id, payload, now, reason=None, command_digest=None):
        """Record attempt intent before crossing the process boundary."""
        try:
            self._validate_command_id(command_id)
            self._validate_reason(reason)
            if not isinstance(payload, dict):
                raise InvalidPayload("payload must be an object")
            for field in ("admission_id", "intent_id", "request_id", "plan_id", "work_id", "product_id", "selector"):
                if not (isinstance(payload.get(field), str) and payload[field].strip()):
                    raise InvalidPayload(f"payload.{field} must be a non-empty string")
            if not self._is_digest(payload.get("tree_digest_before")):
                raise InvalidPayload("payload.tree_digest_before must be 64 lowercase hex chars")
            authorize(actor, "execute", payload["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        ledger_digest = command_digest or digest
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, ledger_digest, now)
            if seen is not None:
                outcome = {
                    "attempt_id": f"attempt-{seen['outcome_sequence']}",
                    "state": "prepared",
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            intent = conn.execute(
                "SELECT * FROM dispatch_intents WHERE intent_id = ?", (payload["intent_id"],)
            ).fetchone()
            if (
                intent is None
                or intent["state"] != "prepared"
                or intent["admission_id"] != payload["admission_id"]
                or intent["plan_id"] != payload["plan_id"]
                or intent["work_id"] != payload["work_id"]
                or intent["product_id"] != payload["product_id"]
            ):
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    NotFound("dispatch intent not found"),
                )
            existing_attempt = conn.execute(
                "SELECT disposition FROM attempts WHERE plan_id = ? AND work_id = ?"
                " ORDER BY CAST(substr(attempt_id, 9) AS INTEGER) DESC LIMIT 1",
                (payload["plan_id"], payload["work_id"]),
            ).fetchone()
            if existing_attempt is not None and existing_attempt["disposition"] != "never_started":
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    DuplicateRequest("an attempt already exists for this work item"),
                )
            sequence = self._next_fact_seq(conn)
            attempt_id = f"attempt-{sequence}"
            conn.execute(
                "INSERT INTO attempts (attempt_id, admission_id, intent_id, request_id,"
                " plan_id, work_id, product_id, state, selector, tree_digest_before,"
                " launched_by, grant_id, created_at, base_commit, allowed_paths_json,"
                " internal_calls, internal_sends, launch_state, invocation_state)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 'prepared', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    attempt_id, payload["admission_id"], payload["intent_id"],
                    payload["request_id"], payload["plan_id"], payload["work_id"],
                    payload["product_id"], payload["selector"],
                    payload["tree_digest_before"], actor.principal_id,
                    actor.grant_id, now_s,
                    payload.get("base_commit"),
                    json.dumps(payload.get("allowed_paths") or [], sort_keys=True),
                    0, 0, 'none', 'none',
                ),
            )
            self._append_fact(
                conn, request_id=payload["request_id"], kind="attempt_prepared",
                actor=actor, command_id=command_id, digest=digest, before=0, after=0,
                reason=reason, now_s=now_s, entity_id=attempt_id,
            )
            self._ledger_insert(
                conn, actor, command_id, ledger_digest, payload["request_id"], 0, sequence
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "attempt_id": attempt_id,
            "state": "prepared",
            "sequence": sequence,
            "replayed": False,
        }

    def mark_attempt_boundary(self, actor, attempt_id, boundary, phase, now):
        """P12-AC02: mark launch/invocation intent/confirmation.

        boundary: 'launch' or 'invocation'
        phase: 'intent' or 'confirmed'
        Never downgrades a confirmed state.
        """
        if boundary not in ("launch", "invocation"):
            raise InvalidPayload("boundary must be launch or invocation")
        if phase not in ("intent", "confirmed"):
            raise InvalidPayload("phase must be intent or confirmed")
        col = "launch_state" if boundary == "launch" else "invocation_state"
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                f"SELECT {col}, product_id, disposition FROM attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if row is None:
                raise NotFound(f"attempt {attempt_id} not found")
            authorize(actor, "execute", row["product_id"], now)
            if row["disposition"] is not None:
                conn.execute("ROLLBACK")
                raise PrerequisiteMissing(
                    "attempt already reconciled; late boundary marker rejected",
                    missing="attempt_already_reconciled",
                )
            current = row[col]
            rank = {"unknown": 0, "none": 0, None: 0, "intent": 1, "confirmed": 2}
            if rank.get(phase, 0) >= rank.get(current, 0):
                conn.execute(f"UPDATE attempts SET {col} = ? WHERE attempt_id = ?", (phase, attempt_id))
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise

    def record_sender_invocation(self, actor, attempt_id, count, now, *, internal_sends=None, internal_sends_known=False):
        """Durably record a sender invocation count before crossing.

        Called immediately before each adapter invocation through
        the trusted CountingSender. Idempotent: never decreases
        the persisted count. This is the P12-RM06 stop-and-hold
        evidence marker (the boundary log entry is the count).
        """
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            raise InvalidPayload("count must be a non-negative integer")
        if internal_sends is not None and (not isinstance(internal_sends, int) or isinstance(internal_sends, bool) or internal_sends < 0):
            raise InvalidPayload("internal_sends must be a non-negative integer")
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT internal_calls, launch_state, invocation_state, internal_sends, product_id, disposition FROM attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if row is None:
                raise NotFound(f"attempt {attempt_id} not found")
            authorize(actor, "execute", row["product_id"], now)
            if row["disposition"] is not None:
                conn.execute("ROLLBACK")
                raise PrerequisiteMissing(
                    "attempt already reconciled; late sender marker rejected",
                    missing="attempt_already_reconciled",
                )
            current = row["internal_calls"]
            new_count = count if (current is None or count > int(current)) else int(current)
            sends = row["internal_sends"]
            if internal_sends_known:
                val = count if internal_sends is None else internal_sends
                if sends is None or (isinstance(sends, int) and not isinstance(sends, bool) and val > sends):
                    sends = val
            else:
                # Invocation/crossing evidence exists but send count is unknown.
                # Do not keep/derive a fabricated zero.
                if sends is None:
                    sends = None
                elif isinstance(sends, int) and not isinstance(sends, bool) and sends > 0:
                    sends = sends  # keep known positive
                else:
                    # 0 (or unknown) becomes unknown once a non-mediated crossing is recorded.
                    sends = None
            # P12-AC02: mark launch/invocation as confirmed evidence
            # before crossing irreversible send boundary.
            conn.execute(
                """
                UPDATE attempts
                SET internal_calls = ?,
                    internal_sends = ?,
                    launch_state = CASE
                        WHEN launch_state = 'none' THEN 'confirmed'
                        WHEN launch_state IS NULL OR launch_state = 'unknown' THEN 'confirmed'
                        ELSE launch_state
                    END,
                    invocation_state = CASE
                        WHEN invocation_state = 'none' THEN 'confirmed'
                        WHEN invocation_state IS NULL OR invocation_state = 'unknown' THEN 'confirmed'
                        ELSE invocation_state
                    END
                WHERE attempt_id = ?
                """,
                (new_count, sends, attempt_id),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise

    def classify_attempt(self, actor, attempt_id, classification, now, reason=None):
        """Record the classified outcome; intent state follows the attempt."""
        try:
            self._validate_reason(reason)
            authorize(actor, "execute", classification.get("product_id"), now)
        except StoreError as exc:
            audit_id = f"attempt:{attempt_id}"
            raise self._deny(actor, audit_id, now, exc) from exc
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if row is None or row["product_id"] != classification.get("product_id"):
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, f"attempt:{attempt_id}", now,
                    NotFound(f"attempt {attempt_id} not found"),
                )
            if row["state"] != "prepared":
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, f"attempt:{attempt_id}", now,
                    InvalidPayload(f"attempt {attempt_id} already classified as {row['state']}"),
                )
            new_state = classification["state"]
            internal_calls = classification.get("internal_calls")
            if internal_calls is not None and not (
                isinstance(internal_calls, int)
                and not isinstance(internal_calls, bool)
                and 0 <= internal_calls <= 2**63 - 1
            ):
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, f"attempt:{attempt_id}", now,
                    InvalidPayload("classification.internal_calls must be a non-negative integer"),
                )
            # Monotonic merge: never lower a durable pre-send marker.
            if internal_calls is None:
                internal_calls = row["internal_calls"]
            elif row["internal_calls"] is not None:
                internal_calls = max(int(internal_calls), int(row["internal_calls"]))
            if "internal_sends" in classification:
                internal_sends = classification.get("internal_sends")
                if internal_sends is None:
                    # Explicit unknown: preserve known positive, otherwise unknown.
                    prev = row["internal_sends"]
                    if isinstance(prev, int) and not isinstance(prev, bool) and prev > 0:
                        internal_sends = prev
                    else:
                        internal_sends = None
                elif row["internal_sends"] is not None and not isinstance(internal_sends, bool):
                    try:
                        prev = row["internal_sends"]
                        if isinstance(prev, int) and not isinstance(prev, bool):
                            internal_sends = max(int(internal_sends), int(prev))
                    except Exception:
                        pass
            else:
                internal_sends = row["internal_sends"]
            rank = {"unknown": 0, "none": 0, None: 0, "intent": 1, "confirmed": 2}
            cur_launch = row["launch_state"]
            cur_inv = row["invocation_state"]
            launch_state = classification.get("launch_state")
            invocation_state = classification.get("invocation_state")
            # Infer no-start states only from explicit no-launch classification
            # when there is no confirmed/intent evidence and state is not unknown.
            if launch_state is None and invocation_state is None and internal_calls == 0 and classification.get("state") in ("held", "completed"):
                inferred_none = bool(classification.get("no_launch")) or (
                    classification.get("receipt_status") is None and classification.get("dispatcher_exit") is None
                )
                if inferred_none:
                    # Never turn unknown into none; unknown means missing evidence.
                    if cur_launch in (None, "none") and cur_launch != "unknown":
                        launch_state = "none"
                    if cur_inv in (None, "none") and cur_inv != "unknown":
                        invocation_state = "none"
            if launch_state is None:
                launch_state = cur_launch
            elif rank.get(cur_launch, 0) > rank.get(launch_state, 0):
                launch_state = cur_launch
            if invocation_state is None:
                invocation_state = cur_inv
            elif rank.get(cur_inv, 0) > rank.get(invocation_state, 0):
                invocation_state = cur_inv
            # Preserve explicit unknown over inferred none.
            if cur_launch == "unknown" and launch_state == "none":
                launch_state = "unknown"
            if cur_inv == "unknown" and invocation_state == "none":
                invocation_state = "unknown"
            conn.execute(
                "UPDATE attempts SET state = ?, receipt_status = ?, dispatcher_exit = ?,"
                " adapter_exit = ?, receipt_digest = ?, report_ref = ?, report_digest = ?,"
                " identity_evidence = ?, tree_digest_after = ?, patch_digest = ?,"
                " patch_paths_json = ?, hold_reasons_json = ?, internal_calls = ?, internal_sends = ?, launch_state = ?, invocation_state = ?, finished_at = ?"
                " WHERE attempt_id = ?",
                (
                    new_state, classification.get("receipt_status"),
                    classification.get("dispatcher_exit"), classification.get("adapter_exit"),
                    classification.get("receipt_digest"), classification.get("report_ref"),
                    classification.get("report_digest"), classification.get("identity_evidence"),
                    classification.get("tree_digest_after"), classification.get("patch_digest"),
                    json.dumps(classification.get("patch_paths") or [], sort_keys=True),
                    json.dumps(classification.get("hold_reasons") or [], sort_keys=True),
                    internal_calls,
                    internal_sends,
                    launch_state,
                    invocation_state,
                    now_s, attempt_id,
                ),
            )
            intent_state = "held" if new_state == "held" else "completed"
            conn.execute(
                "UPDATE dispatch_intents SET state = ? WHERE intent_id = ?",
                (intent_state, row["intent_id"]),
            )
            self._append_fact(
                conn, request_id=row["request_id"],
                kind="attempt_held" if new_state == "held" else "attempt_classified",
                actor=actor, command_id=f"classify:{attempt_id}",
                digest=payload_digest(classification, 0), before=0,
                after=1 if new_state == "completed" else 2,
                reason=reason, now_s=now_s, entity_id=attempt_id,
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return self.get_attempt(actor, attempt_id, now)

    def get_attempt(self, actor, attempt_id, now):
        try:
            authorize(actor, "read_request", None, now)
        except StoreError as exc:
            raise self._deny(actor, f"attempt:{attempt_id}", now, exc) from exc
        row = self._conn.execute(
            "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
        ).fetchone()
        if row is None or row["product_id"] not in actor.products:
            raise self._deny(
                actor, f"attempt:{attempt_id}", now,
                NotFound(f"attempt {attempt_id} not found"),
            )
        result = dict(row)
        result["patch_paths"] = json.loads(row["patch_paths_json"])
        result["hold_reasons"] = json.loads(row["hold_reasons_json"])
        result["inspection"] = (
            json.loads(row["inspection_json"]) if row["inspection_json"] else None
        )
        result["allowed_paths"] = json.loads(row["allowed_paths_json"] or "[]")
        del (
            result["patch_paths_json"],
            result["hold_reasons_json"],
            result["inspection_json"],
            result["allowed_paths_json"],
        )
        return result

    def get_intent_by_admission(self, admission_id):
        """Host-internal intent lookup (no actor scope; callers authorize)."""
        row = self._conn.execute(
            "SELECT * FROM dispatch_intents WHERE admission_id = ?", (admission_id,)
        ).fetchone()
        return dict(row) if row is not None else None

    def attempt_by_sequence(self, sequence):
        """Host-internal lookup by fact sequence (replay discrimination)."""
        row = self._conn.execute(
            "SELECT * FROM attempts WHERE attempt_id = ?", (f"attempt-{sequence}",)
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["patch_paths"] = json.loads(row["patch_paths_json"])
        result["hold_reasons"] = json.loads(row["hold_reasons_json"])
        result["inspection"] = (
            json.loads(row["inspection_json"]) if row["inspection_json"] else None
        )
        result["allowed_paths"] = json.loads(row["allowed_paths_json"] or "[]")
        del (
            result["patch_paths_json"],
            result["hold_reasons_json"],
            result["inspection_json"],
            result["allowed_paths_json"],
        )
        return result

    def find_attempt_by_work(self, plan_id, work_id):
        """Host-internal lookup (no actor scope; callers authorize)."""
        row = self._conn.execute(
            "SELECT * FROM attempts WHERE plan_id = ? AND work_id = ?"
            " ORDER BY CAST(substr(attempt_id, 9) AS INTEGER) DESC LIMIT 1",
            (plan_id, work_id),
        ).fetchone()
        return dict(row) if row is not None else None

    # -- stop, containment, inspection, reconciliation (P07) ---------------------

    def _attempt_for_command(self, actor, command_id, attempt_id, operation, now):
        """Fetch an attempt with uniform not-found + operation authorization."""
        row = self._conn.execute(
            "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
        ).fetchone()
        try:
            self._validate_command_id(command_id)
            if row is None or row["product_id"] not in actor.products:
                raise NotFound(f"attempt {attempt_id} not found")
            authorize(actor, operation, row["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        return row

    def request_stop(self, actor, command_id, payload, now, reason=None):
        attempt_id = payload.get("attempt_id") if isinstance(payload, dict) else None
        row = self._attempt_for_command(actor, command_id, attempt_id, "stop_attempt", now)
        try:
            self._validate_reason(reason)
        except StoreError as exc:
            raise self._deny(actor, command_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                outcome = {
                    "attempt_id": attempt_id,
                    "stop_requested": True,
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            row = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if row["stop_requested_at"] is not None:
                prior_fact = conn.execute(
                    "SELECT sequence FROM facts WHERE kind = 'stop_requested' AND entity_id = ?"
                    " ORDER BY sequence LIMIT 1",
                    (attempt_id,),
                ).fetchone()
                prior_sequence = prior_fact["sequence"] if prior_fact else 0
                self._ledger_insert(
                    conn, actor, command_id, digest, row["request_id"], 0, prior_sequence
                )
                outcome = {
                    "attempt_id": attempt_id,
                    "stop_requested": True,
                    "sequence": prior_sequence,
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            if row["state"] not in ("prepared", "held", "failed"):
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    InvalidPayload(f"attempt {attempt_id} is {row['state']}; stop not applicable"),
                )
            conn.execute(
                "UPDATE attempts SET stop_requested_at = ? WHERE attempt_id = ?",
                (now_s, attempt_id),
            )
            sequence = self._append_fact(
                conn, request_id=row["request_id"], kind="stop_requested", actor=actor,
                command_id=command_id, digest=digest, before=0, after=0,
                reason=reason, now_s=now_s, entity_id=attempt_id,
            )
            self._ledger_insert(conn, actor, command_id, digest, row["request_id"], 0, sequence)
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "attempt_id": attempt_id,
            "stop_requested": True,
            "sequence": sequence,
            "replayed": False,
        }

    def confirm_containment(self, actor, command_id, payload, now, reason=None):
        attempt_id = payload.get("attempt_id") if isinstance(payload, dict) else None
        row = self._attempt_for_command(actor, command_id, attempt_id, "confirm_containment", now)
        contained = payload.get("contained")
        if not isinstance(contained, bool):
            raise self._deny(
                actor, command_id, now,
                InvalidPayload("payload.contained must be a boolean"),
            )
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                outcome = {
                    "attempt_id": attempt_id,
                    "containment_state": "confirmed" if contained else "failed",
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            row = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if row["stop_requested_at"] is None:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    InvalidPayload("stop must be requested before containment confirmation"),
                )
            if row["disposition"] is not None or row["state"] not in (
                "prepared", "held", "failed",
            ):
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    InvalidPayload(
                        f"attempt {attempt_id} is {row['state']}; containment not applicable"
                    ),
                )
            if row["containment_state"] == "confirmed" and not contained:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    InvalidPayload("containment already confirmed; cannot flip to failed"),
                )
            if row["containment_state"] == "confirmed" and contained:
                prior_fact = conn.execute(
                    "SELECT sequence FROM facts WHERE kind = 'containment_confirmed'"
                    " AND entity_id = ? ORDER BY sequence LIMIT 1",
                    (attempt_id,),
                ).fetchone()
                prior_sequence = prior_fact["sequence"] if prior_fact else 0
                self._ledger_insert(
                    conn, actor, command_id, digest, row["request_id"], 1, prior_sequence
                )
                outcome = {
                    "attempt_id": attempt_id,
                    "containment_state": "confirmed",
                    "sequence": prior_sequence,
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            state = "confirmed" if contained else "failed"
            conn.execute(
                "UPDATE attempts SET containment_state = ? WHERE attempt_id = ?",
                (state, attempt_id),
            )
            sequence = self._append_fact(
                conn, request_id=row["request_id"],
                kind="containment_confirmed" if contained else "containment_failed",
                actor=actor, command_id=command_id, digest=digest, before=0, after=0,
                reason=reason, now_s=now_s, entity_id=attempt_id,
            )
            self._ledger_insert(
                conn, actor, command_id, digest, row["request_id"],
                1 if contained else 0, sequence,
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "attempt_id": attempt_id,
            "containment_state": state,
            "sequence": sequence,
            "replayed": False,
        }

    def record_inspection(self, actor, command_id, payload, now, reason=None):
        attempt_id = payload.get("attempt_id") if isinstance(payload, dict) else None
        row = self._attempt_for_command(actor, command_id, attempt_id, "inspect_attempt", now)
        inspection = payload.get("inspection") if isinstance(payload, dict) else None
        try:
            if not isinstance(inspection, dict):
                raise InvalidPayload("payload.inspection must be an object")
            unknown_keys = set(inspection) - {
                "launches", "descendants", "changed_paths",
                "report_present", "external_effects_checked",
            }
            if unknown_keys:
                raise InvalidPayload(f"inspection has unknown fields: {sorted(unknown_keys)}")
            launches = inspection.get("launches")
            if isinstance(launches, bool) or not isinstance(launches, int) or launches < 0:
                raise InvalidPayload("inspection.launches must be a non-negative integer")
            # P12-AC02: one no-start rule everywhere. A positive
            # durable sender marker contradicts a zero-launch claim
            # (the marker proves the sender may have crossed, which
            # is not proof of delivery — hence hold, not release).
            if launches == 0 and attempt_has_activity_evidence(row):
                raise PrerequisiteMissing(
                    "inspection launches contradict durable sender marker",
                    missing="sender_evidence_contradicts_no_start",
                )
            descendants = inspection.get("descendants")
            if not isinstance(descendants, list) or not all(
                isinstance(d, dict)
                and set(d) == {"pid", "alive"}
                and isinstance(d.get("pid"), int)
                and not isinstance(d.get("pid"), bool)
                and d["pid"] > 0
                and isinstance(d.get("alive"), bool)
                for d in descendants
            ):
                raise InvalidPayload("inspection.descendants must be [{pid>0, alive}]")
            changed = inspection.get("changed_paths")
            if not isinstance(changed, list) or not all(
                isinstance(c, str) and c.strip() and not c.startswith("/")
                and ".." not in Path(c).parts
                for c in changed
            ):
                raise InvalidPayload("inspection.changed_paths must be relative paths")
            inspection = {
                **inspection,
                "changed_paths": list(dict.fromkeys(changed)),
            }
            if not isinstance(inspection.get("report_present"), bool):
                raise InvalidPayload("inspection.report_present must be a boolean")
            if not isinstance(inspection.get("external_effects_checked"), bool):
                raise InvalidPayload("inspection.external_effects_checked must be a boolean")
            self._validate_reason(reason)
        except StoreError as exc:
            raise self._deny(actor, command_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                outcome = {
                    "attempt_id": attempt_id,
                    "inspection": inspection,
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            current_row = conn.execute(
                "SELECT state, disposition FROM attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if current_row["disposition"] is not None or current_row["state"] not in (
                "prepared", "held", "failed",
            ):
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    InvalidPayload(
                        f"attempt {attempt_id} is {current_row['state']}; inspection not applicable"
                    ),
                )
            conn.execute(
                "UPDATE attempts SET inspection_json = ? WHERE attempt_id = ?",
                (json.dumps(inspection, sort_keys=True), attempt_id),
            )
            sequence = self._append_fact(
                conn, request_id=row["request_id"], kind="inspection_recorded",
                actor=actor, command_id=command_id, digest=digest, before=0, after=0,
                reason=reason, now_s=now_s, entity_id=attempt_id,
            )
            self._ledger_insert(conn, actor, command_id, digest, row["request_id"], 0, sequence)
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "attempt_id": attempt_id,
            "inspection": inspection,
            "sequence": sequence,
            "replayed": False,
        }

    def reconcile_readiness(self, attempt_id, disposition=None):
        """Host-internal prerequisite snapshot for disposition choices."""
        row = self._conn.execute(
            "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
        ).fetchone()
        if row is None:
            return {"exists": False, "can_reconcile": False, "missing": ["attempt"]}
        inspection = json.loads(row["inspection_json"]) if row["inspection_json"] else None
        recorded_paths = set(json.loads(row["patch_paths_json"]))
        alive = [d for d in (inspection or {}).get("descendants", []) if d.get("alive")]
        never_started_ok = bool(
            inspection
            and attempt_no_start(row)
            and inspection.get("launches") == 0
            and inspection.get("changed_paths") == []
            and inspection.get("report_present") is False
            and row["receipt_status"] is None
            and row["dispatcher_exit"] is None
            and row["report_ref"] is None
            and not recorded_paths
            and not alive
            and inspection.get("external_effects_checked") is True
        )
        missing = []
        if row["disposition"] is not None:
            missing.append("already_reconciled")
        if row["state"] == "completed":
            if disposition is not None and disposition != "accept_outcome":
                missing.append("completed_requires_accept_outcome")
        else:
            if row["containment_state"] != "confirmed":
                missing.append("containment_confirmation")
            if inspection is None:
                missing.append("inspection")
            else:
                if alive:
                    missing.append("descendants_alive")
                if inspection.get("external_effects_checked") is not True:
                    missing.append("external_effects_unchecked")
                if disposition in ("accept_outcome", "quarantined") and not recorded_paths.issubset(
                    set(inspection.get("changed_paths") or [])
                ):
                    missing.append("inspection_incomplete")
                if disposition == "never_started" and not never_started_ok:
                    if attempt_has_activity_evidence(row):
                        missing.append("sender_evidence_contradicts_no_start")
                    missing.append("never_started_evidence")
        if disposition == "never_started" and attempt_has_activity_evidence(row) and \
                "sender_evidence_contradicts_no_start" not in missing:
            missing.append("sender_evidence_contradicts_no_start")
        return {
            "exists": True,
            "state": row["state"],
            "disposition": row["disposition"],
            "containment_confirmed": row["containment_state"] == "confirmed",
            "inspection_present": inspection is not None,
            "never_started_evidence_ok": never_started_ok,
            "descendants_alive": alive,
            "can_reconcile": not missing,
            "missing": missing,
        }

    def reconcile_attempt(self, actor, command_id, payload, now, reason=None):
        attempt_id = payload.get("attempt_id") if isinstance(payload, dict) else None
        disposition = payload.get("disposition") if isinstance(payload, dict) else None
        row = self._attempt_for_command(actor, command_id, attempt_id, "reconcile_attempt", now)
        try:
            if disposition not in ("never_started", "accept_outcome", "quarantined"):
                raise InvalidPayload(
                    "payload.disposition must be never_started, accept_outcome, or quarantined"
                )
            self._validate_reason(reason)
        except StoreError as exc:
            raise self._deny(actor, command_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                current = conn.execute(
                    "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
                ).fetchone()
                outcome = {
                    "attempt_id": attempt_id,
                    "disposition": disposition,
                    "state": current["state"] if current else None,
                    "receipt_status": current["receipt_status"] if current else None,
                    "dispatcher_exit": current["dispatcher_exit"] if current else None,
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            row = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if row["disposition"] is not None:
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    InvalidPayload(
                        f"attempt {attempt_id} already reconciled as {row['disposition']}"
                    ),
                )
            if row["state"] == "completed" and disposition != "accept_outcome":
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    InvalidPayload(
                        "a completed attempt can only be reconciled as accept_outcome"
                    ),
                )
            if row["state"] not in ("prepared", "held", "failed", "completed"):
                conn.execute("ROLLBACK")
                raise self._deny(
                    actor, command_id, now,
                    InvalidPayload(
                        f"attempt {attempt_id} is {row['state']}; reconcile not applicable"
                    ),
                )
            inspection = json.loads(row["inspection_json"]) if row["inspection_json"] else None
            if row["state"] != "completed":
                if row["containment_state"] != "confirmed":
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        PrerequisiteMissing(
                            "containment is not confirmed",
                            missing="containment_confirmation",
                        ),
                    )
                if inspection is None:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        PrerequisiteMissing("inspection is missing", missing="inspection"),
                    )
                alive = [d for d in inspection.get("descendants", []) if d.get("alive")]
                if alive:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        PrerequisiteMissing(
                            "descendants are still alive", missing="descendants_alive"
                        ),
                    )
                if inspection.get("external_effects_checked") is not True:
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        PrerequisiteMissing(
                            "external effects were not checked",
                            missing="external_effects_unchecked",
                        ),
                    )
                recorded_paths = set(json.loads(row["patch_paths_json"]))
                if disposition in ("accept_outcome", "quarantined") and not recorded_paths.issubset(
                    set(inspection.get("changed_paths") or [])
                ):
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        PrerequisiteMissing(
                            "inspection does not cover the recorded patch paths",
                            missing="inspection_incomplete",
                        ),
                    )
                if disposition == "never_started" and attempt_has_activity_evidence(row):
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        PrerequisiteMissing(
                            "durable sender marker contradicts never-started claim",
                            missing="sender_evidence_contradicts_no_start",
                        ),
                    )
                if disposition == "never_started" and not (
                    attempt_no_start(row)
                    and inspection.get("launches") == 0
                    and inspection.get("changed_paths") == []
                    and inspection.get("report_present") is False
                    and row["receipt_status"] is None
                    and row["dispatcher_exit"] is None
                    and row["report_ref"] is None
                    and not recorded_paths
                    and inspection.get("external_effects_checked") is True
                ):
                    conn.execute("ROLLBACK")
                    raise self._deny(
                        actor, command_id, now,
                        PrerequisiteMissing(
                            "never-started evidence is incomplete",
                            missing="never_started_evidence",
                        ),
                    )
            conn.execute(
                "UPDATE attempts SET state = 'reconciled', disposition = ?, reconciled_at = ?"
                " WHERE attempt_id = ?",
                (disposition, now_s, attempt_id),
            )
            conn.execute(
                "UPDATE dispatch_intents SET state = ? WHERE intent_id = ?",
                ("released" if disposition == "never_started" else "completed", row["intent_id"]),
            )
            conn.execute(
                "UPDATE slot_state SET admission_id = NULL, updated_at = ?, updated_by = ?"
                " WHERE id = 1 AND admission_id = ?",
                (now_s, actor.principal_id, row["admission_id"]),
            )
            if disposition == "never_started":
                # P12-RM03: the durable no-start proof releases the
                # allowance reservation exactly once in the same
                # transaction; an already-settled/released row is
                # left untouched (idempotent by state check).
                conn.execute(
                    "UPDATE allowance_reservations SET state = 'released', updated_at = ?"
                    " WHERE admission_id = ? AND state = 'outstanding'",
                    (now_s, row["admission_id"]),
                )
            sequence = self._append_fact(
                conn, request_id=row["request_id"], kind="attempt_reconciled",
                actor=actor, command_id=command_id, digest=digest, before=0, after=0,
                reason=reason, now_s=now_s, entity_id=attempt_id,
            )
            self._ledger_insert(conn, actor, command_id, digest, row["request_id"], 0, sequence)
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        attempt = self.get_attempt(actor, attempt_id, now)
        return {
            "attempt_id": attempt_id,
            "disposition": disposition,
            "state": attempt["state"],
            "receipt_status": attempt["receipt_status"],
            "sequence": sequence,
            "replayed": False,
        }

    # -- independent verification and acceptance (P08) ---------------------------

    def record_verification(self, actor, command_id, payload, now, reason=None):
        try:
            self._validate_command_id(command_id)
            self._validate_reason(reason)
            if not isinstance(payload, dict):
                raise InvalidPayload("payload must be an object")
            attempt_row = self._conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?", (payload.get("attempt_id"),)
            ).fetchone() if isinstance(payload.get("attempt_id"), str) else None
            if attempt_row is None or attempt_row["product_id"] not in actor.products:
                raise NotFound(f"attempt {payload.get('attempt_id')} not found")
            authorize(actor, "verify_attempt", attempt_row["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                outcome = {
                    "verification_id": f"verification-{seen['outcome_sequence']}",
                    "attempt_id": payload["attempt_id"],
                    "result": payload["result"],
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            sequence = self._next_fact_seq(conn)
            verification_id = f"verification-{sequence}"
            conn.execute(
                "INSERT INTO verifications (verification_id, attempt_id, request_id,"
                " plan_id, work_id, product_id, tree_digest, patch_digest,"
                " criteria_digest, oracle_version, result, checks_json, verified_by,"
                " grant_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    verification_id, payload["attempt_id"], attempt_row["request_id"],
                    attempt_row["plan_id"], attempt_row["work_id"],
                    attempt_row["product_id"], payload["tree_digest"],
                    payload.get("patch_digest"), payload["criteria_digest"],
                    payload["oracle_version"], payload["result"],
                    json.dumps(payload["checks"], sort_keys=True),
                    actor.principal_id, actor.grant_id, now_s,
                ),
            )
            self._append_fact(
                conn, request_id=attempt_row["request_id"], kind="verification_recorded",
                actor=actor, command_id=command_id, digest=digest, before=0, after=0,
                reason=reason, now_s=now_s, entity_id=verification_id,
            )
            self._ledger_insert(
                conn, actor, command_id, digest, attempt_row["request_id"], 0, sequence
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "verification_id": verification_id,
            "attempt_id": payload["attempt_id"],
            "result": payload["result"],
            "checks": payload["checks"],
            "sequence": sequence,
            "replayed": False,
        }

    def accept_attempt(self, actor, command_id, payload, now, reason=None):
        """Record independent acceptance bound to a passing verification."""
        attempt_id = payload.get("attempt_id") if isinstance(payload, dict) else None
        verification_id = payload.get("verification_id") if isinstance(payload, dict) else None
        attempt_row = self._conn.execute(
            "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
        ).fetchone() if isinstance(attempt_id, str) else None
        try:
            self._validate_command_id(command_id)
            self._validate_reason(reason)
            if attempt_row is None or attempt_row["product_id"] not in actor.products:
                raise NotFound(f"attempt {attempt_id} not found")
            authorize(actor, "accept_attempt", attempt_row["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                outcome = {
                    "acceptance_id": f"acceptance-{seen['outcome_sequence']}",
                    "attempt_id": attempt_id,
                    "verification_id": verification_id,
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            attempt_row = conn.execute(
                "SELECT * FROM attempts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            verification = conn.execute(
                "SELECT * FROM verifications WHERE verification_id = ?", (verification_id,)
            ).fetchone()
            def refuse(exc):
                conn.execute("ROLLBACK")
                return self._deny(actor, command_id, now, exc)

            if verification is None or verification["attempt_id"] != attempt_id:
                raise refuse(NotFound(f"verification {verification_id} not found"))
            eligible = attempt_row["state"] == "completed" or (
                attempt_row["state"] == "reconciled"
                and attempt_row["disposition"] == "accept_outcome"
                and attempt_row["receipt_status"] == "completed"
            )
            if not eligible:
                raise refuse(
                    PrerequisiteMissing(
                        "attempt outcome is not eligible for acceptance",
                        missing="eligible_attempt",
                    )
                )
            if verification["result"] != "passed":
                raise refuse(
                    PrerequisiteMissing(
                        f"verification result is {verification['result']}",
                        missing="passing_verification",
                    )
                )
            checks = json.loads(verification["checks_json"])
            required_checks = {
                "tree_available", "tree_digest_match", "summary_format",
                "manifest_bytes_unchanged", "changed_files_allowlist",
            }
            passed_ids = {c["id"] for c in checks if c.get("status") == "passed"}
            if not required_checks.issubset(passed_ids):
                raise refuse(
                    PrerequisiteMissing(
                        "verification is missing required passing checks",
                        missing="passing_verification",
                    )
                )
            if attempt_row["identity_evidence"] != "present":
                raise refuse(
                    PrerequisiteMissing(
                        "mandatory identity evidence is missing",
                        missing="identity_evidence",
                    )
                )
            hold_reasons = json.loads(attempt_row["hold_reasons_json"] or "[]")
            if "model_substitution" in hold_reasons:
                raise refuse(
                    PrerequisiteMissing(
                        "model substitution was recorded for this attempt",
                        missing="selector_evidence",
                    )
                )
            # P12-Q: insufficient identity proof (missing/malformed/
            # contradictory/unverified evidence) also blocks
            # acceptance after reconciliation, exactly like a
            # confirmed substitution. Violation-specific reasons
            # other than model_substitution are covered by the
            # same fail-closed guard.
            insufficient_identity = any(
                reason == "missing_identity_evidence"
                or reason
                in (
                    "effective_unverified",
                    "incompatible_namespace",
                    "malformed_report",
                    "contradictory_report",
                    "report_missing",
                    "compliance_violation",
                    "first_effective_mismatch",
                )
                or reason.endswith("_missing")
                or reason.endswith("_mismatch")
                for reason in hold_reasons
            )
            if insufficient_identity:
                raise refuse(
                    PrerequisiteMissing(
                        "model identity evidence is insufficient or violated for this attempt",
                        missing="selector_evidence",
                    )
                )
            existing_acceptance = conn.execute(
                "SELECT * FROM acceptances WHERE attempt_id = ? ORDER BY acceptance_id LIMIT 1",
                (attempt_id,),
            ).fetchone()
            if existing_acceptance is not None:
                existing_sequence = int(existing_acceptance["acceptance_id"].split("-")[1])
                existing_plan = self._plan_row(conn, attempt_row["plan_id"])
                self._ledger_insert(
                    conn, actor, command_id, digest, attempt_row["request_id"],
                    existing_plan["revision"], existing_sequence,
                )
                outcome = {
                    "acceptance_id": existing_acceptance["acceptance_id"],
                    "attempt_id": attempt_id,
                    "verification_id": existing_acceptance["verification_id"],
                    "sequence": existing_sequence,
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            # P12-R ordering: attempts carrying an allowance
            # reservation must have a matched reconciliation result
            # before final acceptance (settlement precedes accept).
            reservation_row = conn.execute(
                "SELECT reservation_id FROM allowance_reservations"
                " WHERE admission_id = ?",
                (attempt_row["admission_id"],),
            ).fetchone()
            if reservation_row is not None:
                latest = conn.execute(
                    "SELECT status FROM reconciliation_results WHERE attempt_id = ?"
                    " ORDER BY CAST(substr(result_id, 5) AS INTEGER) DESC LIMIT 1",
                    (attempt_id,),
                ).fetchone()
                if latest is None or latest["status"] != "matched":
                    raise refuse(
                        PrerequisiteMissing(
                            "billing reconciliation has not matched for this attempt",
                            missing="billing_reconciliation",
                        )
                    )
            if verification["tree_digest"] != attempt_row["tree_digest_after"]:
                raise refuse(
                    WrongDigest(
                        "verification tree digest does not match the attempt artifact",
                        reason="wrong_digest",
                    )
                )
            plan = self._plan_row(conn, attempt_row["plan_id"])
            current_plan = conn.execute(
                "SELECT * FROM plans WHERE request_id = ? ORDER BY revision DESC LIMIT 1",
                (attempt_row["request_id"],),
            ).fetchone()
            if verification["criteria_digest"] != current_plan["criteria_digest"]:
                raise refuse(
                    WrongDigest(
                        "verification criteria are stale against the current plan",
                        reason="stale_criteria",
                    )
                )
            if actor.principal_id in (attempt_row["launched_by"], verification["verified_by"]):
                raise refuse(
                    SelfReview("the launcher and verifier cannot accept their own work")
                )
            sequence = self._next_fact_seq(conn)
            acceptance_id = f"acceptance-{sequence}"
            conn.execute(
                "INSERT INTO acceptances (acceptance_id, attempt_id, verification_id,"
                " request_id, plan_id, work_id, product_id, tree_digest, criteria_digest,"
                " accepted_by, approver_kind, grant_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    acceptance_id, attempt_id, verification_id,
                    attempt_row["request_id"], attempt_row["plan_id"],
                    attempt_row["work_id"], attempt_row["product_id"],
                    attempt_row["tree_digest_after"], plan["criteria_digest"],
                    actor.principal_id, actor.kind, actor.grant_id, now_s,
                ),
            )
            conn.execute(
                "INSERT INTO pending_operations (operation_id, operation_type, status,"
                " request_id, product_id, created_sequence, created_at)"
                " VALUES (?, 'contextist_acceptance_sync', 'pending', ?, ?, ?, ?)",
                (f"op-{sequence}", attempt_row["request_id"], attempt_row["product_id"], sequence, now_s),
            )
            self._append_fact(
                conn, request_id=attempt_row["request_id"], kind="acceptance_recorded",
                actor=actor, command_id=command_id, digest=digest, before=0, after=0,
                reason=reason, now_s=now_s, entity_id=acceptance_id,
            )
            self._ledger_insert(
                conn, actor, command_id, digest, attempt_row["request_id"],
                plan["revision"], sequence,
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "acceptance_id": acceptance_id,
            "attempt_id": attempt_id,
            "verification_id": verification_id,
            "sequence": sequence,
            "replayed": False,
        }

    def _scoped_row(self, actor, table, key_column, key_value, now, label):
        try:
            authorize(actor, "read_request", None, now)
        except StoreError as exc:
            raise self._deny(actor, f"{label}:{key_value}", now, exc) from exc
        row = self._conn.execute(
            f"SELECT * FROM {table} WHERE {key_column} = ?", (key_value,)
        ).fetchone()
        if row is None or row["product_id"] not in actor.products:
            raise self._deny(
                actor, f"{label}:{key_value}", now,
                NotFound(f"{label} {key_value} not found"),
            )
        return dict(row)

    def get_verification(self, actor, verification_id, now):
        result = self._scoped_row(
            actor, "verifications", "verification_id", verification_id, now, "verification"
        )
        result["checks"] = json.loads(result.pop("checks_json"))
        return result

    def get_acceptance(self, actor, acceptance_id, now):
        return self._scoped_row(
            actor, "acceptances", "acceptance_id", acceptance_id, now, "acceptance"
        )

    def get_acceptance_by_attempt(self, actor, attempt_id, now):
        attempt = self.get_attempt(actor, attempt_id, now)
        row = self._conn.execute(
            "SELECT * FROM acceptances WHERE attempt_id = ?"
            " ORDER BY CAST(substr(acceptance_id, 12) AS INTEGER) DESC LIMIT 1",
            (attempt_id,),
        ).fetchone()
        if row is None:
            return None
        return dict(row)

    def mark_acceptance_synced(self, actor, acceptance_id, now):
        """Mark the acceptance sync pending operation delivered (host-internal tx)."""
        row = self._conn.execute(
            "SELECT * FROM acceptances WHERE acceptance_id = ?", (acceptance_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"acceptance {acceptance_id} not found")
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            sequence = int(acceptance_id.split("-")[1])
            cursor = conn.execute(
                "UPDATE pending_operations SET status = 'delivered', delivered_at = ?"
                " WHERE operation_id = ? AND status = 'pending'",
                (now_s, f"op-{sequence}"),
            )
            if cursor.rowcount == 0:
                conn.execute("COMMIT")
                return {"acceptance_id": acceptance_id, "synced": True, "replayed": True}
            self._append_fact(
                conn, request_id=row["request_id"], kind="acceptance_synced",
                actor=actor, command_id=f"sync:{acceptance_id}",
                digest=payload_digest({"acceptance_id": acceptance_id}, 0),
                before=0, after=0, reason=None, now_s=now_s, entity_id=acceptance_id,
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {"acceptance_id": acceptance_id, "synced": True}

    # -- operational measurements (P09) -----------------------------------------

    def record_observation(self, actor, command_id, payload, now, reason=None):
        """Record one normalized call/attempt measurement observation."""
        try:
            self._validate_command_id(command_id)
            self._validate_reason(reason)
            if not isinstance(payload, dict):
                raise InvalidPayload("payload must be an object")
            for field in ("request_id", "product_id", "role", "evidence_source"):
                if not (isinstance(payload.get(field), str) and payload[field].strip()):
                    raise InvalidPayload(f"payload.{field} must be a non-empty string")
            if payload.get("role") not in ("reasoning", "worker", "verification", "acceptance"):
                raise InvalidPayload("payload.role must be reasoning/worker/verification/acceptance")
            if not isinstance(payload.get("metrics"), dict) or not payload["metrics"]:
                raise InvalidPayload("payload.metrics must be a non-empty object")
            for _name, _entry in payload["metrics"].items():
                if not isinstance(_entry, dict) or _entry.get("status") not in (
                    "measured", "estimated", "unavailable", "unsupported",
                ):
                    raise InvalidPayload(f"metrics.{_name} has an invalid status")
                if _entry["status"] in ("measured", "estimated"):
                    _value = _entry.get("value")
                    if (
                        isinstance(_value, bool)
                        or not isinstance(_value, (int, float))
                        or not math.isfinite(_value)
                        or _value < 0
                    ):
                        raise InvalidPayload(f"metrics.{_name}.value must be finite and non-negative")
            if not isinstance(payload.get("route") or {}, dict):
                raise InvalidPayload("payload.route must be an object")
            if payload.get("attempt_id"):
                _attempt = self._conn.execute(
                    "SELECT request_id, plan_id, work_id, product_id FROM attempts"
                    " WHERE attempt_id = ?",
                    (payload["attempt_id"],),
                ).fetchone()
                if (
                    _attempt is None
                    or _attempt["request_id"] != payload["request_id"]
                    or _attempt["product_id"] != payload["product_id"]
                    or (
                        payload.get("plan_id") is not None
                        and _attempt["plan_id"] != payload["plan_id"]
                    )
                    or (
                        payload.get("work_id") is not None
                        and _attempt["work_id"] != payload["work_id"]
                    )
                ):
                    raise InvalidPayload("payload attempt/plan/work do not belong to the request")
            authorize(actor, "record_observation", payload["product_id"], now)
        except StoreError as exc:
            audit_id = command_id if isinstance(command_id, str) and command_id else "<invalid>"
            raise self._deny(actor, audit_id, now, exc) from exc
        digest = payload_digest(payload, 0)
        now_s = format_time(now)
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            seen = self._command_replay(conn, actor, command_id, digest, now)
            if seen is not None:
                outcome = {
                    "observation_id": f"observation-{seen['outcome_sequence']}",
                    "sequence": seen["outcome_sequence"],
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome
            self._request_in_scope(
                conn, actor, command_id, payload["request_id"], payload["product_id"], now
            )
            sequence = self._next_fact_seq(conn)
            observation_id = f"observation-{sequence}"
            conn.execute(
                "INSERT INTO observations (observation_id, attempt_id, request_id,"
                " plan_id, work_id, product_id, role, actor_id, route_json, started_at,"
                " ended_at, elapsed_ms, queue_ms, terminal_reason, evidence_source,"
                " metrics_json, recorded_by, grant_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    observation_id, payload.get("attempt_id"), payload["request_id"],
                    payload.get("plan_id"), payload.get("work_id"), payload["product_id"],
                    payload["role"], payload.get("actor_id") or actor.principal_id,
                    json.dumps(payload.get("route") or {}, sort_keys=True),
                    payload.get("started_at"), payload.get("ended_at"),
                    payload.get("elapsed_ms"), payload.get("queue_ms"),
                    payload.get("terminal_reason"), payload["evidence_source"],
                    json.dumps(payload["metrics"], sort_keys=True),
                    actor.principal_id, actor.grant_id, now_s,
                ),
            )
            self._append_fact(
                conn, request_id=payload["request_id"], kind="observation_recorded",
                actor=actor, command_id=command_id, digest=digest, before=0, after=0,
                reason=reason, now_s=now_s, entity_id=observation_id,
            )
            self._ledger_insert(
                conn, actor, command_id, digest, payload["request_id"], 0, sequence
            )
            self._fault_hook("before_commit")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        return {
            "observation_id": observation_id,
            "sequence": sequence,
            "replayed": False,
        }

    def list_observations(self, actor, request_id, now):
        self.get_request(actor, request_id, now)
        rows = self._conn.execute(
            "SELECT * FROM observations WHERE request_id = ?"
            " ORDER BY CAST(substr(observation_id, 13) AS INTEGER)",
            (request_id,),
        ).fetchall()
        results = []
        for row in rows:
            entry = dict(row)
            entry["route"] = json.loads(row["route_json"])
            entry["metrics"] = json.loads(row["metrics_json"])
            del entry["route_json"], entry["metrics_json"]
            results.append(entry)
        return results

    def list_product_rows(self, table, product_id, since=None, until=None):
        """Host-internal product-window rows for measurement aggregation.

        Window bounds are parsed to instants and normalized to
        canonical UTC text; the window is half-open [since, until).
        """
        allowed = {"attempts", "verifications", "acceptances", "evaluations", "observations", "requests", "admissions"}
        if table not in allowed:
            raise InvalidPayload(f"unsupported measurement table {table!r}")
        query = f"SELECT * FROM {table} WHERE product_id = ?"
        params = [product_id]
        if since is not None:
            query += " AND created_at >= ?"
            params.append(format_time(parse_time(since)))
        if until is not None:
            query += " AND created_at < ?"
            params.append(format_time(parse_time(until)))
        rows = self._conn.execute(query + " ORDER BY created_at", params).fetchall()
        return [dict(row) for row in rows]

    def list_fact_rows(self, kinds, product_id, since=None, until=None):
        """Host-internal fact rows for a product (via their request).

        Product-level facts (pause_set/pause_cleared) carry the
        product_id as request_id and are included directly.
        """
        placeholders = ", ".join("?" for _ in kinds)
        query = (
            "SELECT f.* FROM facts f"
            " WHERE (f.request_id IN (SELECT request_id FROM requests WHERE product_id = ?)"
            "        OR f.request_id = ?)"
            f" AND f.kind IN ({placeholders})"
        )
        params = [product_id, product_id, *kinds]
        if since is not None:
            query += " AND f.created_at >= ?"
            params.append(format_time(parse_time(since)))
        if until is not None:
            query += " AND f.created_at < ?"
            params.append(format_time(parse_time(until)))
        rows = self._conn.execute(query + " ORDER BY f.sequence", params).fetchall()
        return [dict(row) for row in rows]

    def head_sequence(self):
        """Current global fact sequence (both views read the same head)."""
        return self._head_sequence()

    # -- operator inspection --------------------------------------------------

    def _head_sequence(self):
        row = self._conn.execute(
            "SELECT COALESCE(MAX(sequence), 0) AS seq FROM facts"
        ).fetchone()
        return row["seq"]

    def list_facts(self, request_id=None):
        if request_id is None:
            rows = self._conn.execute("SELECT * FROM facts ORDER BY sequence").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM facts WHERE request_id = ? ORDER BY sequence",
                (request_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_pending_operations(self):
        rows = self._conn.execute(
            "SELECT * FROM pending_operations ORDER BY created_sequence"
        ).fetchall()
        return [dict(row) for row in rows]

    def list_audit(self):
        rows = self._conn.execute("SELECT * FROM audit ORDER BY id").fetchall()
        return [dict(row) for row in rows]
