"""Local MCP-style adapter for granted handoff snapshot reads (P12-V).

Transport is in-process handling or local stdio only: line-delimited
JSON-RPC 2.0 messages over the caller's stdin/stdout streams. There
is no network listener, no registration, no credential issuance,
and no tunnel.

Authority never comes from protocol arguments. Every request
re-resolves the caller through the trusted identity provider
(operator-configured outside the protocol: an in-process callable
or the protected principal mapping file) and then reauthorizes the
underlying read grant in the store. Missing identity, unresolvable
identity, expired/revoked authorization, and forged role/scope
arguments are all rejected; there is no anonymous fallback.

The adapter exposes exactly one tool, `read_handoff_snapshot`,
returning only the content the caller's grant already authorizes
plus scoped citations to that same snapshot. There is no listing,
no write operation, no Contextist pass-through, and no direct
database or file access: all reads go through
`HandoffService.read_granted`.

Remote transport authentication (for example OAuth-bound identity)
is a separate future requirement and is deliberately not claimed
here; see docs/handoff-snapshots.md.
"""

import argparse
import json
import sys
from datetime import datetime, timezone

from .handoff import HandoffService
from .store import (
    AdmissionDenied,
    Forbidden,
    GrantExpired,
    GrantRevoked,
    InvalidPayload,
    StoreError,
    load_mapping,
    parse_time,
    resolve_principal,
)

TOOL_NAME = "read_handoff_snapshot"
_ALLOWED_ARGUMENTS = {"snapshot_id", "offset", "limit"}

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
UNAUTHORIZED = -32001
ACCESS_DENIED = -32003


class MappingFileIdentityProvider:
    """Resolve the operator-configured external id from the mapping.

    The mapping is re-read on every call so revocation/expiry in
    the protected file takes effect immediately. The external id
    is server configuration, never a protocol argument.
    """

    def __init__(self, mapping_path, external_id):
        self._mapping_path = mapping_path
        self._external_id = external_id

    def resolve(self):
        return resolve_principal(load_mapping(self._mapping_path), self._external_id)


class StaticIdentityProvider:
    """In-process provider holding one already-resolved principal.

    The principal is cached: mapping revocation is not observed
    until the embedder supplies a fresh principal (or revokes the
    grant row). Embedders needing live mapping revocation should
    use MappingFileIdentityProvider or a provider that re-resolves
    on every call.
    """

    def __init__(self, principal):
        self._principal = principal

    def resolve(self):
        return self._principal


def _scoped_facts(snapshot_id, digest, content):
    """Minimum approved facts for the original continuity questions.

    Facts are derived only from the granted snapshot content and
    each carries a citation bound to the snapshot digest. Missing
    or contradicted evidence yields an explicit insufficient fact
    and never supports an affirmative claim.
    """
    facts = []
    sources = content.get("sources") if isinstance(content, dict) else None
    if not isinstance(sources, list):
        sources = []
    for source in sources:
        if not isinstance(source, dict):
            continue
        revision = source.get("revision")
        source_id = source.get("source_id")
        source_digest = source.get("digest")
        # The full stored identity is the complete revision/digest
        # pair; display abbreviations (first 12 chars) are never
        # storage identity.
        full_identity = source_digest if isinstance(source_digest, str) else None
        display_prefix_12 = full_identity[:12] if isinstance(full_identity, str) else None
        has_full = isinstance(full_identity, str) and len(full_identity) == 64
        facts.append(
            {
                "fact_id": f"revision_identity:{source_id}",
                "question_scope": "revision_identity",
                "claim": "full_revision_identity_recorded" if has_full else "revision_identity_insufficient",
                "source_id": source_id,
                "source_revision": revision,
                "full_identity_digest": full_identity,
                "display_prefix_12": display_prefix_12,
                "display_only": True,
                "storage_rule": "full_identity_required_display_prefix_not_identity",
                "citation": {
                    "snapshot_id": snapshot_id,
                    "snapshot_digest": digest,
                    "source_id": source_id,
                    "source_revision": revision,
                    "source_digest": source_digest,
                },
            }
        )
    if not any(f.get("question_scope") == "revision_identity" for f in facts):
        facts.append(
            {
                "fact_id": "revision_identity:missing",
                "question_scope": "revision_identity",
                "claim": "revision_identity_insufficient",
                "citation": {"snapshot_id": snapshot_id, "snapshot_digest": digest},
            }
        )

    acceptances = content.get("acceptance") if isinstance(content, dict) else None
    if not isinstance(acceptances, list):
        acceptances = []
    # Shipment is never claimed from acceptance alone.
    latest = acceptances[-1] if acceptances and isinstance(acceptances[-1], dict) else None
    if latest is not None and latest.get("acceptance_id"):
        facts.append(
            {
                "fact_id": f"shipment_status:{latest.get('acceptance_id')}",
                "question_scope": "shipment_status",
                "claim": "accepted_artifact_recorded_not_release",
                "acceptance_recorded": True,
                "acceptance_id": latest.get("acceptance_id"),
                "accepted_attempt_id": latest.get("attempt_id"),
                "release_recorded": False,
                "release_status": "not_recorded",
                "shipped_claim_supported": False,
                "citation": {
                    "snapshot_id": snapshot_id,
                    "snapshot_digest": digest,
                    "acceptance_id": latest.get("acceptance_id"),
                    "verification_id": latest.get("verification_id"),
                    "attempt_id": latest.get("attempt_id"),
                    "tree_digest": latest.get("tree_digest"),
                },
            }
        )
    else:
        facts.append(
            {
                "fact_id": "shipment_status:missing",
                "question_scope": "shipment_status",
                "claim": "shipment_evidence_insufficient",
                "acceptance_recorded": False,
                "release_recorded": False,
                "release_status": "not_recorded",
                "shipped_claim_supported": False,
                "citation": {"snapshot_id": snapshot_id, "snapshot_digest": digest},
            }
        )
    return facts


class HandoffMcpAdapter:
    """Narrow JSON-RPC adapter over granted snapshot reads."""

    def __init__(self, store, identity_provider, now_fn=None):
        self._service = HandoffService(store)
        self._identity_provider = identity_provider
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

    # -- helpers --------------------------------------------------------

    @staticmethod
    def _error(request_id, code, message, reason=None):
        error = {"code": code, "message": message}
        if reason is not None:
            error["data"] = {"reason": reason}
        return {"jsonrpc": "2.0", "id": request_id, "error": error}

    @staticmethod
    def _success(request_id, result):
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _resolve_actor(self, request_id):
        """Return (principal, None) or (None, error_response)."""
        try:
            principal = self._identity_provider.resolve()
        except Exception:  # noqa: BLE001 - any resolution failure is unauthorized
            return None, self._error(
                request_id, UNAUTHORIZED, "caller identity could not be resolved",
                reason="identity_unresolvable",
            )
        if principal is None:
            return None, self._error(
                request_id, UNAUTHORIZED, "caller identity is required",
                reason="identity_missing",
            )
        return principal, None

    # -- dispatch -------------------------------------------------------

    def handle(self, message):
        """Handle one decoded JSON-RPC message; None means no reply."""
        if not isinstance(message, dict):
            return self._error(None, INVALID_REQUEST, "request must be an object")
        request_id = message.get("id")
        if message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            return self._error(
                request_id, INVALID_REQUEST,
                "request must be JSON-RPC 2.0 with a method string",
            )
        # JSON-RPC notifications (no id) are never answered and
        # never dispatched: MCP clients send them after
        # initialize, and executing a notification tools/call
        # would produce an unsolicited side effect.
        if "id" not in message:
            return None
        method = message["method"]
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return self._error(request_id, INVALID_PARAMS, "params must be an object")
        if method == "initialize":
            return self._success(
                request_id,
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "factorist-handoff", "version": "1"},
                },
            )
        if method == "tools/list":
            _actor, error = self._resolve_actor(request_id)
            if error is not None:
                return error
            return self._success(request_id, {"tools": [self._tool_schema()]})
        if method == "tools/call":
            return self._call_tool(request_id, params)
        return self._error(request_id, METHOD_NOT_FOUND, f"unknown method {method!r}")

    @staticmethod
    def _tool_schema():
        return {
            "name": TOOL_NAME,
            "description": (
                "Read one approved handoff snapshot under the caller's "
                "read grant. Authorization is checked on every call."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "snapshot_id": {"type": "string"},
                    "offset": {"type": "integer", "minimum": 0},
                    "limit": {"type": "integer", "minimum": 1},
                },
                "required": ["snapshot_id"],
                "additionalProperties": False,
            },
        }

    def _call_tool(self, request_id, params):
        actor, error = self._resolve_actor(request_id)
        if error is not None:
            return error
        name = params.get("name")
        if name != TOOL_NAME:
            return self._error(
                request_id, INVALID_PARAMS, f"unknown tool {name!r}",
                reason="unknown_tool",
            )
        arguments = params.get("arguments")
        if not isinstance(arguments, dict):
            return self._error(
                request_id, INVALID_PARAMS, "tool arguments must be an object"
            )
        unknown = sorted(set(arguments) - _ALLOWED_ARGUMENTS)
        if unknown:
            # Authority is never accepted from protocol arguments:
            # role/scope/principal keys (or anything else) are
            # rejected outright rather than honored or ignored.
            return self._error(
                request_id, INVALID_PARAMS,
                f"unsupported tool arguments: {', '.join(unknown)}",
                reason="unsupported_arguments",
            )
        snapshot_raw = arguments.get("snapshot_id")
        snapshot_id = snapshot_raw.strip() if isinstance(snapshot_raw, str) else None
        if not snapshot_id:
            return self._error(
                request_id, INVALID_PARAMS, "snapshot_id is required",
                reason="snapshot_id_required",
            )
        offset = arguments.get("offset", 0)
        limit = arguments.get("limit")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            return self._error(
                request_id, INVALID_PARAMS, "offset must be a non-negative integer",
                reason="invalid_offset",
            )
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0
        ):
            return self._error(
                request_id, INVALID_PARAMS, "limit must be a positive integer",
                reason="invalid_limit",
            )
        try:
            read = self._service.read_granted(
                actor, snapshot_id, self._now_fn(), offset=offset, limit=limit
            )
        except StoreError as exc:
            reason = exc.fields.get("reason", exc.code)
            if isinstance(exc, (Forbidden, GrantRevoked, GrantExpired)):
                code = UNAUTHORIZED
                layer = "principal"
            elif isinstance(exc, AdmissionDenied):
                code = ACCESS_DENIED
                layer = "handoff_grant"
            elif isinstance(exc, InvalidPayload):
                code = INVALID_PARAMS
                layer = "request"
            else:
                code = ACCESS_DENIED
                layer = "handoff_grant"
            response = self._error(request_id, code, exc.detail, reason=str(reason))
            response["error"].setdefault("data", {})["layer"] = layer
            return response
        work = read["content"]["work"]
        scoped_facts = _scoped_facts(read["snapshot_id"], read["digest"], read["content"])
        return self._success(
            request_id,
            {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "snapshot_id": read["snapshot_id"],
                                "digest": read["digest"],
                                "content": read["content"],
                                "page": read["page"],
                                "citations": [
                                    {
                                        "snapshot_id": read["snapshot_id"],
                                        "digest": read["digest"],
                                        "work_id": work["work_id"],
                                        "plan_id": work["plan_id"],
                                        "request_id": work["request_id"],
                                        "product_id": work["product_id"],
                                    }
                                ],
                                "scoped_facts": scoped_facts,
                            },
                            sort_keys=True,
                        ),
                    }
                ],
                "structuredContent": {
                    "snapshot_id": read["snapshot_id"],
                    "digest": read["digest"],
                    "page": read["page"],
                },
                "isError": False,
            },
        )

    def serve_stdio(self, stdin, stdout):
        """Serve line-delimited JSON-RPC until EOF (local stdio only)."""
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                response = self._error(None, PARSE_ERROR, "invalid JSON")
                stdout.write(json.dumps(response, sort_keys=True) + "\n")
                stdout.flush()
                continue
            response = self.handle(message)
            if response is not None:
                stdout.write(json.dumps(response, sort_keys=True) + "\n")
                stdout.flush()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="factorist-handoff-mcp")
    parser.add_argument("--db", required=True)
    parser.add_argument("--mapping", required=True)
    parser.add_argument("--external-id", required=True)
    parser.add_argument(
        "--now", default=None,
        help="operator-configured clock override (ISO-8601); defaults to real UTC",
    )
    args = parser.parse_args(argv)
    from .store import RequestStore

    if args.now is not None:
        try:
            parse_time(args.now)
        except ValueError:
            parser.error("--now must be an ISO-8601 timestamp")
    store = RequestStore(args.db)
    try:
        adapter = HandoffMcpAdapter(
            store,
            MappingFileIdentityProvider(args.mapping, args.external_id),
            now_fn=(lambda: args.now) if args.now is not None else None,
        )
        adapter.serve_stdio(sys.stdin, sys.stdout)
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
