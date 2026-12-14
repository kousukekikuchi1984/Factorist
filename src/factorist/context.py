"""Authoritative-context registration and retrieval (P02).

Factorist owns product lookup: sources are registered in the local
store with scope links, revision and digest binding. Contextist is
used through the protected adapter for work initialization and
reads; its work context supplements — never replaces — Factorist's
mandatory-source resolution.

Retrieval resolves mandatory rules before optional observations,
verifies each cited file's digest against the registered digest,
and reports omissions and blockers visibly. A principal without
product scope receives a uniform not-found: no content, excerpt,
digest, or existence signal.
"""

import hashlib
from pathlib import Path

from .contextist_adapter import ContextistAdapterError
from .store import Forbidden, NotFound, StoreError, authorize, parse_time

AUTHORITY_RANK = {"mandatory": 0, "specification": 1, "decision": 2, "observation": 3}
SCOPE_RANK = {"work": 0, "project": 1, "system": 2, "product": 3, "organization": 4}
EXCERPT_LIMIT = 200


class ContextService:
    def __init__(self, store, adapter, sources_root, db_identity=None):
        self.store = store
        self.adapter = adapter
        self.sources_root = Path(sources_root)
        if db_identity is not None:
            self.db_identity = db_identity
        else:
            db_path = getattr(adapter, "db_path", None)
            self.db_identity = Path(db_path).name if db_path else "contextist-db"

    def register_source(self, actor, command_id, payload, now, reason=None):
        return self.store.register_source(actor, command_id, payload, now, reason=reason)

    def initialize_work_context(self, actor, command_id, payload, now, reason=None):
        """Initialize the Contextist work (idempotent) and record the link.

        Authorization and product binding are checked before any
        external call. The Contextist initialize uses a deterministic
        command ID, so a retry after a local failure replays safely.
        """
        request_id = payload.get("request_id")
        try:
            authorize(actor, "initialize_context", payload.get("product_id"), now)
        except StoreError as exc:
            raise self.store._deny(actor, command_id, now, exc) from exc
        row = self.store.fetch_request_row(request_id)
        if row is None or row["product_id"] != payload.get("product_id"):
            raise self.store._deny(
                actor, command_id, now,
                NotFound(f"request {request_id} not found"),
            )
        # Link-first: a retry never re-initializes externally when a
        # link already exists; record_context_link replays or conflicts.
        existing = self.store.get_context_link(request_id)
        if existing is not None:
            return self.store.record_context_link(
                actor,
                command_id,
                {
                    "request_id": request_id,
                    "product_id": row["product_id"],
                    "contextist_work_id": existing["contextist_work_id"],
                    "contextist_db_identity": existing["contextist_db_identity"],
                    "head_revision": existing["head_revision"],
                    "head_generation": existing["head_generation"],
                },
                now,
                reason=reason,
            )
        head = self.adapter.initialize(
            payload["contextist_work_id"],
            payload.get("title") or f"Factorist work {request_id}",
            f"factorist-{request_id}-{payload['contextist_work_id']}-init",
        )
        return self.store.record_context_link(
            actor,
            command_id,
            {
                "request_id": request_id,
                "product_id": row["product_id"],
                "contextist_work_id": payload["contextist_work_id"],
                "contextist_db_identity": payload.get(
                    "contextist_db_identity", self.db_identity
                ),
                "head_revision": head["revision"],
                "head_generation": head["generation"],
            },
            now,
            reason=reason,
        )

    def _read_source_file(self, locator):
        """Return (status, path, text) for a file: locator under the root."""
        if not isinstance(locator, str) or not locator.startswith("file:"):
            return "locator_not_file", None, None
        relative = Path(locator[len("file:"):])
        if relative.is_absolute() or ".." in relative.parts:
            return "locator_outside_root", None, None
        root = self.sources_root.resolve()
        path = (root / relative).resolve()
        if not path.is_relative_to(root):
            return "locator_outside_root", None, None
        if not path.is_file():
            return "missing", path, None
        return "ok", path, path.read_bytes()

    def retrieve_context(self, actor, request_id, now, include_full_text=False):
        try:
            authorize(actor, "retrieve_context", None, now)
        except StoreError as exc:
            raise self.store._deny(actor, f"retrieve:{request_id}", now, exc) from exc
        row = self.store.fetch_request_row(request_id)
        if row is None or row["product_id"] not in actor.products:
            raise self.store._deny(
                actor, f"retrieve:{request_id}", now,
                NotFound(f"request {request_id} not found"),
            )
        product_id = row["product_id"]
        citations = []
        omissions = []
        blockers = []
        for source in self.store.list_current_sources(product_id, request_id):
            for older in self.store.list_source_history(
                source["source_id"], product_id=product_id
            ):
                if older["revision"] < source["revision"]:
                    omissions.append(
                        {
                            "source_id": older["source_id"],
                            "revision": older["revision"],
                            "reason": "superseded",
                        }
                    )
            if source.get("effective_from") and parse_time(
                source["effective_from"]
            ) > parse_time(now):
                omissions.append(
                    {
                        "source_id": source["source_id"],
                        "revision": source["revision"],
                        "reason": "not_yet_effective",
                    }
                )
                if source["authority_class"] == "mandatory":
                    blockers.append(source["source_id"])
                continue
            status, _path, data = self._read_source_file(source["locator"])
            reason = None
            if status != "ok":
                reason = status
            elif hashlib.sha256(data).hexdigest() != source["digest"]:
                reason = "digest_mismatch"
            if reason is not None:
                omissions.append(
                    {
                        "source_id": source["source_id"],
                        "revision": source["revision"],
                        "reason": reason,
                    }
                )
                if source["authority_class"] == "mandatory":
                    blockers.append(source["source_id"])
                continue
            text = data.decode("utf-8", errors="replace")
            citation = {
                "source_id": source["source_id"],
                "revision": source["revision"],
                "scope_type": source["scope_type"],
                "scope_id": source["scope_id"],
                "authority_class": source["authority_class"],
                "locator": source["locator"],
                "digest": source["digest"],
                "custodian": source["custodian"],
                "selector": source.get("selector"),
                "audience": source.get("audience"),
                "digest_verified": True,
                "excerpt": text[:EXCERPT_LIMIT],
            }
            if include_full_text:
                citation["text"] = text
            citations.append(citation)
        citations.sort(
            key=lambda c: (
                AUTHORITY_RANK[c["authority_class"]],
                SCOPE_RANK[c["scope_type"]],
                c["source_id"],
            )
        )
        contextist = None
        link = self.store.get_context_link(request_id)
        if link is not None and self.adapter is None:
            blockers.append(f"contextist:{link['contextist_work_id']}")
            omissions.append(
                {
                    "source_id": f"contextist:{link['contextist_work_id']}",
                    "revision": link["head_revision"],
                    "reason": "unavailable:adapter_not_configured",
                }
            )
            contextist = {"work_id": link["contextist_work_id"], "unavailable": True}
        elif link is not None:
            try:
                read_result = self.adapter.read(link["contextist_work_id"])
                head = read_result.get("head", {})
                mandatory = read_result.get("mandatory", {}) or {}

                def texts(rows):
                    return [
                        row.get("?text")
                        for row in rows or []
                        if isinstance(row, dict) and row.get("?text") is not None
                    ]

                contextist = {
                    "work_id": link["contextist_work_id"],
                    "revision": head.get("revision"),
                    "generation": head.get("generation"),
                    "mandatory_sections": sorted(mandatory.keys()),
                    "mandatory": {
                        "objectives": texts(mandatory.get("objectives")),
                        "constraints": texts(mandatory.get("constraints")),
                        "questions": texts(mandatory.get("questions")),
                    },
                }
            except ContextistAdapterError as exc:
                blockers.append(f"contextist:{link['contextist_work_id']}")
                omissions.append(
                    {
                        "source_id": f"contextist:{link['contextist_work_id']}",
                        "revision": link["head_revision"],
                        "reason": f"unavailable:{exc.code}",
                    }
                )
                contextist = {
                    "work_id": link["contextist_work_id"],
                    "unavailable": True,
                    "code": exc.code,
                }
        return {
            "status": "blocked" if blockers else "ready",
            "request_id": request_id,
            "product_id": product_id,
            "access": {
                "principal_id": actor.principal_id,
                "grant_id": actor.grant_id,
                "decision": "allowed",
            },
            "citations": citations,
            "omissions": omissions,
            "blockers": blockers,
            "contextist": contextist,
        }

    def read_evidence(self, actor, request_id, evidence_id, now):
        """Read one Contextist evidence reference for an authorized request."""
        try:
            authorize(actor, "retrieve_context", None, now)
        except StoreError as exc:
            raise self.store._deny(actor, f"evidence:{request_id}", now, exc) from exc
        row = self.store.fetch_request_row(request_id)
        if row is None or row["product_id"] not in actor.products:
            raise self.store._deny(
                actor, f"evidence:{request_id}", now,
                NotFound(f"request {request_id} not found"),
            )
        link = self.store.get_context_link(request_id)
        if link is None:
            raise self.store._deny(
                actor, f"evidence:{request_id}", now,
                NotFound(f"request {request_id} not found"),
            )
        if self.adapter is None:
            raise ContextistAdapterError(
                "adapter_not_configured", "no Contextist adapter configured"
            )
        return self.adapter.read_evidence(link["contextist_work_id"], evidence_id)
