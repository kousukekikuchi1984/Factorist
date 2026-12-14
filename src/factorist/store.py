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
    return parse_time(value).isoformat().replace("+00:00", "Z")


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
"""

PAYLOAD_FIELDS = {"request_id", "product_id", "title"}
IDENTITY_CLAIM_FIELDS = {"principal", "principal_id", "actor", "role", "grant_id"}


class RequestStore:
    """SQLite-backed command boundary (see module docstring)."""

    def __init__(self, path, fault_hook=None):
        self.path = str(path)
        self._fault_hook = fault_hook or (lambda point: None)
        self._conn = sqlite3.connect(self.path, isolation_level=None, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        existing_version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if existing_version > 4:
            raise SchemaIncompatible(
                f"store schema version {existing_version} is newer than supported version 4"
            )
        self._init_schema()
        self._migrate_pending_operations()
        self._migrate_proposals_columns()
        self._check_schema_columns()
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version < 4:
            self._conn.execute("PRAGMA user_version=4")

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

    def _check_schema_columns(self):
        expected = {
            "requests": {
                "request_id", "product_id", "title", "state", "version",
                "created_at", "updated_at",
            },
            "facts": {
                "sequence", "request_id", "kind", "actor_id", "actor_kind",
                "grant_id", "command_id", "correlation_id", "payload_digest",
                "before_version", "after_version", "reason", "created_at",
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
            "idempotencies": {
                "principal_id", "command_id", "payload_digest", "request_id",
                "outcome_version", "outcome_sequence",
            },
            "audit": {
                "id", "created_at", "external_id", "principal_id",
                "command_id", "code",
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
