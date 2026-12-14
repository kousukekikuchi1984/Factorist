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

from .store import Forbidden, NotFound, authorize

AUTHORITY_RANK = {"mandatory": 0, "specification": 1, "decision": 2, "observation": 3}
SCOPE_RANK = {"work": 0, "project": 1, "system": 2, "product": 3, "organization": 4}
EXCERPT_LIMIT = 200


class ContextService:
    def __init__(self, store, adapter, sources_root, db_identity="contextist-db"):
        self.store = store
        self.adapter = adapter
        self.sources_root = Path(sources_root)
        self.db_identity = db_identity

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
        except Exception as exc:
            raise self.store._deny(actor, command_id, now, exc) from exc
        row = self.store.fetch_request_row(request_id)
        if row is None or row["product_id"] != payload.get("product_id"):
            raise self.store._deny(
                actor, command_id, now,
                NotFound(f"request {request_id} not found"),
            )
        head = self.adapter.initialize(
            payload["contextist_work_id"],
            payload.get("title") or f"Factorist work {request_id}",
            f"factorist-{request_id}-init",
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
        path = self.sources_root / relative
        if not path.is_file():
            return "missing", path, None
        return "ok", path, path.read_bytes()

    def retrieve_context(self, actor, request_id, now):
        try:
            authorize(actor, "retrieve_context", None, now)
        except Exception as exc:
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
            citations.append(
                {
                    "source_id": source["source_id"],
                    "revision": source["revision"],
                    "scope_type": source["scope_type"],
                    "scope_id": source["scope_id"],
                    "authority_class": source["authority_class"],
                    "locator": source["locator"],
                    "digest": source["digest"],
                    "digest_verified": True,
                    "excerpt": text[:EXCERPT_LIMIT],
                }
            )
            for older in self.store.list_source_history(source["source_id"]):
                if older["revision"] < source["revision"]:
                    omissions.append(
                        {
                            "source_id": older["source_id"],
                            "revision": older["revision"],
                            "reason": "superseded",
                        }
                    )
        citations.sort(
            key=lambda c: (
                AUTHORITY_RANK[c["authority_class"]],
                SCOPE_RANK[c["scope_type"]],
                c["source_id"],
            )
        )
        contextist = None
        link = self.store.get_context_link(request_id)
        if link is not None:
            try:
                read_result = self.adapter.read(link["contextist_work_id"])
                head = read_result.get("head", {})
                mandatory = read_result.get("mandatory", {})
                contextist = {
                    "work_id": link["contextist_work_id"],
                    "revision": head.get("revision"),
                    "generation": head.get("generation"),
                    "mandatory_sections": sorted(mandatory.keys()),
                }
            except Exception:
                blockers.append(f"contextist:{link['contextist_work_id']}")
                contextist = {"work_id": link["contextist_work_id"], "unavailable": True}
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
