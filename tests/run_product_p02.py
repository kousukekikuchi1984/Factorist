#!/usr/bin/env python3
"""P02 authoritative-context scenarios against the real Contextist (offline).

Fetches the pinned Contextist, builds it, and drives the product
context service through a protected adapter:

- the actual pinned rule (workspace/README.md bytes, copied into an
  isolated sources root) is registered as a mandatory source with
  its sha256 digest;
- work context is initialized in a disposable Contextist DB and the
  Factorist link + pending-op delivery are recorded;
- retrieval returns revision-bound, digest-verified citations;
- supersession shows current vs superseded versions;
- altering then withholding the mandatory file produces a visible
  blocker both times; restoring it recovers readiness;
- a foreign principal (other product) receives neither content nor
  a revealing excerpt, across a store restart.

Usage: python3 tests/run_product_p02.py [--keep]
"""

import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.context import ContextService  # noqa: E402
from factorist.contextist_adapter import ContextistAdapter  # noqa: E402
from factorist.store import NotFound, RequestStore, load_mapping, resolve_principal  # noqa: E402
from run_integration_clis import build_env, run  # noqa: E402

NOW = "2026-01-01T00:00:00Z"
OPS = [
    "create_request",
    "read_request",
    "register_source",
    "initialize_context",
    "retrieve_context",
]


def entry(external, principal, products):
    return {
        "external_id": external,
        "principal_id": principal,
        "kind": "human",
        "grant_id": f"grant-{principal}",
        "operations": OPS,
        "products": products,
        "expires_at": "2030-01-01T00:00:00Z",
        "revoked": False,
    }


def digest_bytes(data):
    return hashlib.sha256(data).hexdigest()


def main(argv):
    keep = "--keep" in argv
    tmp = Path(tempfile.mkdtemp(prefix="factorist-p02-"))
    try:
        workspace = tmp / "ws"
        run(
            [
                sys.executable,
                str(ROOT / "scripts/fetch_workspace.py"),
                str(workspace),
                "--component",
                "Contextist",
            ],
            label="fetch pinned Contextist",
        )
        target = tmp / "build" / "Contextist"
        run(
            ["cargo", "build", "--release", "--locked"],
            cwd=workspace / "sources" / "Contextist",
            env=build_env(target),
            label="cargo build Contextist",
        )
        binary = target / "release" / "contextist"
        assert binary.is_file(), f"missing built binary {binary}"

        sources_root = tmp / "sources"
        sources_root.mkdir()
        rule_v1 = (ROOT / "workspace/README.md").read_bytes()
        (sources_root / "rule-v1.txt").write_bytes(rule_v1)
        rule_v2 = rule_v1 + b"\nClarification: display prefixes are allowed; storage stays full-length.\n"
        (sources_root / "rule-v2.txt").write_bytes(rule_v2)

        mapping_path = tmp / "mapping.json"
        mapping_path.write_text(
            json.dumps(
                {
                    "principals": [
                        entry("os:alice", "alice", ["factorist"]),
                        entry("os:mallory", "mallory", ["other"]),
                    ]
                }
            ),
            encoding="utf-8",
        )
        policy_path = tmp / "contextist-policy.json"
        policy_path.write_text(
            json.dumps(
                {
                    "principal": "factorist-context",
                    "work": {
                        "factorist-r1": ["read", "initialize", "plan", "update"]
                    },
                }
            ),
            encoding="utf-8",
        )
        policy_path.chmod(0o600)
        assert stat.S_IMODE(policy_path.stat().st_mode) == 0o600

        store = RequestStore(tmp / "requests.sqlite")
        adapter = ContextistAdapter(binary, tmp / "contextist.sqlite", policy_path)
        service = ContextService(store, adapter, sources_root, db_identity="p02-contextist")

        def actor(external):
            return resolve_principal(load_mapping(mapping_path), external)

        alice = actor("os:alice")
        store.create_request(
            alice,
            "cmd-create-r1",
            {
                "request_id": "R1",
                "product_id": "factorist",
                "title": "Shorten manifest display",
            },
            NOW,
        )
        service.register_source(
            alice,
            "cmd-reg-rule-1",
            {
                "source_id": "manifest-rule",
                "product_id": "factorist",
                "scope_type": "product",
                "locator": "file:rule-v1.txt",
                "digest": digest_bytes(rule_v1),
                "authority_class": "mandatory",
                "custodian": "workspace-maintainers",
                "supersedes_revision": 0,
            },
            NOW,
        )
        link = service.initialize_work_context(
            alice,
            "cmd-init-r1",
            {
                "request_id": "R1",
                "product_id": "factorist",
                "contextist_work_id": "factorist-r1",
                "title": "R1 context",
            },
            NOW,
        )
        assert link["head_revision"] == 1, link
        assert store.list_pending_operations()[0]["status"] == "delivered"

        result = service.retrieve_context(alice, "R1", NOW)
        assert result["status"] == "ready", result
        assert result["citations"][0]["digest"] == digest_bytes(rule_v1)
        assert result["citations"][0]["digest_verified"] is True
        assert result["contextist"]["revision"] == 1
        print("PASS register-initialize-retrieve: real Contextist link, digest-verified mandatory citation")

        service.register_source(
            alice,
            "cmd-reg-rule-2",
            {
                "source_id": "manifest-rule",
                "product_id": "factorist",
                "scope_type": "product",
                "locator": "file:rule-v2.txt",
                "digest": digest_bytes(rule_v2),
                "authority_class": "mandatory",
                "custodian": "workspace-maintainers",
                "supersedes_revision": 1,
            },
            NOW,
        )
        result = service.retrieve_context(alice, "R1", NOW)
        assert [c["revision"] for c in result["citations"]] == [2], result
        assert {
            "source_id": "manifest-rule",
            "revision": 1,
            "reason": "superseded",
        } in result["omissions"], result["omissions"]
        print("PASS supersession: current v2 cited, v1 listed as superseded omission")

        (sources_root / "rule-v2.txt").write_text("Altered rule.\n", encoding="utf-8")
        result = service.retrieve_context(alice, "R1", NOW)
        assert result["status"] == "blocked" and result["blockers"] == ["manifest-rule"], result
        assert result["citations"] == []
        print("PASS altered-mandatory: visible blocker, no citation")

        (sources_root / "rule-v2.txt").unlink()
        result = service.retrieve_context(alice, "R1", NOW)
        assert result["status"] == "blocked", result
        assert any(o["reason"] == "missing" for o in result["omissions"]), result
        print("PASS withheld-mandatory: visible blocker (missing)")

        (sources_root / "rule-v2.txt").write_bytes(rule_v2)
        mallory = actor("os:mallory")
        try:
            service.retrieve_context(mallory, "R1", NOW)
            raise AssertionError("foreign principal retrieved context")
        except NotFound as exc:
            rendered = json.dumps({"detail": exc.detail, "fields": exc.fields})
            assert "full" not in rendered and digest_bytes(rule_v2) not in rendered
            assert "manifest-rule" not in rendered
        print("PASS foreign-principal: uniform not-found, no content/digest/excerpt")

        store.close()
        reopened = RequestStore(tmp / "requests.sqlite")
        service2 = ContextService(reopened, adapter, sources_root, db_identity="p02-contextist")
        result = service2.retrieve_context(alice, "R1", NOW)
        assert result["status"] == "ready", result
        reopened.close()
        print("PASS restart: ready after reopening the store (policy file mode 0600 kept outside sources)")

        print("PASS: all P02 authoritative-context scenarios")
    finally:
        if keep:
            print(f"artifacts kept under {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
