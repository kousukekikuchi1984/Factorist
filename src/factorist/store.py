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
contents (digests and codes only).
"""

import hashlib
import json
import sqlite3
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


def load_mapping(path):
    """Load the operator-controlled principal mapping (no secrets)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    entries = data.get("principals")
    if not isinstance(entries, list):
        raise InvalidPayload("mapping must contain a principals list")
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
    grant_id TEXT NOT NULL,
    command_id TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    before_version INTEGER NOT NULL,
    after_version INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_operations (
    operation_id TEXT PRIMARY KEY,
    operation_type TEXT NOT NULL,
    status TEXT NOT NULL,
    request_id TEXT NOT NULL,
    product_id TEXT NOT NULL,
    created_sequence INTEGER NOT NULL,
    created_at TEXT NOT NULL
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
"""

PAYLOAD_FIELDS = {"request_id", "product_id", "title"}
IDENTITY_CLAIM_FIELDS = {"principal", "principal_id", "actor", "role", "grant_id"}


class RequestStore:
    """SQLite-backed command boundary (see module docstring)."""

    def __init__(self, path, fault_hook=None):
        self.path = str(path)
        self._fault_hook = fault_hook or (lambda point: None)
        self._conn = sqlite3.connect(self.path, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)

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
    ):
        """Create a request in one transaction (current row + fact + pending op).

        Identical authorized replays return the original outcome with
        ``replayed: True`` and write nothing. Returns a dict with
        request_id, version, sequence, head_sequence, replayed.
        """
        correlation_id = correlation_id or command_id
        try:
            self._validate_create_payload(payload)
            authorize(actor, "create_request", payload["product_id"], now)
        except StoreError as exc:
            raise self._deny(actor, command_id, now, exc) from exc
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
                    "head_sequence": self._head_sequence(),
                    "replayed": True,
                }
                conn.execute("COMMIT")
                return outcome

            existing = conn.execute(
                "SELECT version FROM requests WHERE request_id = ?",
                (payload["request_id"],),
            ).fetchone()
            current_version = existing["version"] if existing else 0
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
                "INSERT INTO facts (request_id, kind, actor_id, grant_id, command_id,"
                " correlation_id, payload_digest, before_version, after_version, created_at)"
                " VALUES (?, 'request_created', ?, ?, ?, ?, ?, 0, 1, ?)",
                (
                    payload["request_id"],
                    actor.principal_id,
                    actor.grant_id,
                    command_id,
                    correlation_id,
                    digest,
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
        except StoreError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        return {
            "request_id": payload["request_id"],
            "version": 1,
            "sequence": sequence,
            "head_sequence": self._head_sequence(),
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

    def get_request(self, actor, request_id, now):
        """Read a request by ID at its recorded sequence (grant-checked)."""
        try:
            authorize(actor, "read_request", None, now)
        except StoreError as exc:
            raise self._deny(actor, f"read:{request_id}", now, exc) from exc
        row = self._conn.execute(
            "SELECT * FROM requests WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is None:
            raise self._deny(
                actor, f"read:{request_id}", now, NotFound(f"request {request_id} not found")
            )
        if row["product_id"] not in actor.products:
            raise self._deny(
                actor,
                f"read:{request_id}",
                now,
                Forbidden(f"grant {actor.grant_id} is not scoped to product {row['product_id']!r}"),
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
