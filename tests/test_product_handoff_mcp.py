"""P12-V: local MCP adapter for granted handoff reads (offline tests)."""

import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from factorist.handoff import HandoffService  # noqa: E402
from factorist.handoff_mcp import (  # noqa: E402
    HandoffMcpAdapter,
    MappingFileIdentityProvider,
    StaticIdentityProvider,
)
from test_product_verification import NOW, VerificationTestCase, patched_validator  # noqa: E402


class HandoffMcpTest(VerificationTestCase):
    def setUp(self):
        super().setUp()
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        doc["principals"].append(
            {
                "external_id": "os:owner",
                "principal_id": "owner",
                "kind": "human",
                "grant_id": "grant-owner",
                "operations": ["read_request", "approve_handoff"],
                "products": ["factorist"],
                "expires_at": "2030-01-01T00:00:00Z",
                "revoked": False,
            }
        )
        doc["principals"].append(
            {
                "external_id": "os:reader",
                "principal_id": "reader",
                "kind": "human",
                "grant_id": "grant-reader",
                "operations": ["read_request"],
                "products": ["factorist"],
                "expires_at": "2030-01-01T00:00:00Z",
                "revoked": False,
            }
        )
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")
        self.handoff = HandoffService(self.store)
        outcome = self.execute({"scripts/validate_manifest.py": patched_validator()})
        self.assertEqual(outcome["state"], "completed", outcome)
        self.verification = self.verify(outcome["attempt_id"])
        self.snapshot = self.handoff.build_snapshot(
            self.actor("os:olga"), {"request_id": "R1", "work_id": "W1"}, NOW
        )
        self.handoff.decide_snapshot(
            self.actor("os:owner"),
            "cmd-handoff-approve-v",
            {
                "snapshot_id": self.snapshot["snapshot_id"],
                "digest": self.snapshot["digest"],
                "recipient_principal_id": "reader",
                "expected_version": 0,
                "decision": "approved",
            },
            NOW,
            "Approved for MCP handoff fixture",
        )
        self.grant = self.handoff.issue_grant(
            self.actor("os:owner"),
            "cmd-grant-v",
            {
                "snapshot_id": self.snapshot["snapshot_id"],
                "digest": self.snapshot["digest"],
                "recipient_principal_id": "reader",
                "expires_at": "2026-01-01T23:00:00Z",  # within 24h of NOW (P12-RM11)
            },
            NOW,
        )
        self.adapter = HandoffMcpAdapter(
            self.store,
            StaticIdentityProvider(self.actor("os:reader")),
            now_fn=lambda: NOW,
        )

    def _call(self, adapter=None, arguments=None, request_id=7):
        adapter = adapter or self.adapter
        return adapter.handle(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "tools/call",
                "params": {
                    "name": "read_handoff_snapshot",
                    "arguments": arguments
                    if arguments is not None
                    else {"snapshot_id": self.snapshot["snapshot_id"]},
                },
            }
        )

    def _text_payload(self, response):
        self.assertIn("result", response, response)
        return json.loads(response["result"]["content"][0]["text"])

    def test_discovery_exposes_only_the_granted_read_tool(self):
        initialize = self.adapter.handle(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        )
        self.assertEqual(initialize["result"]["serverInfo"]["name"], "factorist-handoff")
        listed = self.adapter.handle(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        )
        tools = listed["result"]["tools"]
        self.assertEqual([t["name"] for t in tools], ["read_handoff_snapshot"])
        self.assertFalse(tools[0]["inputSchema"]["additionalProperties"])

    def test_valid_read_returns_preview_digest_and_scoped_citations(self):
        preview = self.handoff.preview_snapshot(
            self.actor("os:owner"), self.snapshot["snapshot_id"], NOW
        )
        payload = self._text_payload(self._call())
        self.assertEqual(payload["digest"], preview["digest"])
        self.assertEqual(payload["digest"], self.snapshot["digest"])
        self.assertEqual(payload["citations"][0]["work_id"], "W1")
        self.assertEqual(payload["citations"][0]["request_id"], "R1")
        self.assertEqual(payload["page"]["total"], 1)

    def test_missing_and_unresolvable_identity_denied(self):
        anonymous = HandoffMcpAdapter(
            self.store, StaticIdentityProvider(None), now_fn=lambda: NOW
        )
        response = self._call(adapter=anonymous)
        self.assertEqual(response["error"]["data"]["reason"], "identity_missing")
        self.assertNotIn("result", response)
        ghost = HandoffMcpAdapter(
            self.store,
            MappingFileIdentityProvider(self.mapping_path, "os:nobody"),
            now_fn=lambda: NOW,
        )
        response = self._call(adapter=ghost)
        self.assertEqual(response["error"]["data"]["reason"], "identity_unresolvable")
        listed = ghost.handle(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}}
        )
        self.assertEqual(listed["error"]["data"]["reason"], "identity_unresolvable")

    def test_forged_authority_arguments_rejected(self):
        response = self._call(
            arguments={
                "snapshot_id": self.snapshot["snapshot_id"],
                "principal_id": "owner",
                "role": "owner",
            }
        )
        self.assertEqual(response["error"]["data"]["reason"], "unsupported_arguments")
        self.assertNotIn("result", response)

    def test_expired_grant_and_revocation_deny_each_call(self):
        expired = HandoffMcpAdapter(
            self.store,
            StaticIdentityProvider(self.actor("os:reader")),
            now_fn=lambda: "2027-06-01T00:00:00Z",
        )
        response = self._call(adapter=expired)
        self.assertEqual(response["error"]["data"]["reason"], "grant_expired")
        self.assertEqual(response["error"]["data"]["layer"], "handoff_grant")
        # Revocation between calls on the same adapter session.
        self.assertIn("result", self._call())
        self.handoff.revoke_grant(
            self.actor("os:owner"),
            "cmd-revoke-v",
            {"grant_row_id": self.grant["grant_row_id"]},
            NOW,
            "Session revocation check",
        )
        response = self._call()
        self.assertEqual(response["error"]["data"]["reason"], "grant_revoked")

    def test_mapping_revocation_between_calls_denies(self):
        adapter = HandoffMcpAdapter(
            self.store,
            MappingFileIdentityProvider(self.mapping_path, "os:reader"),
            now_fn=lambda: NOW,
        )
        self.assertIn("result", self._call(adapter=adapter))
        doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
        for entry in doc["principals"]:
            if entry["external_id"] == "os:reader":
                entry["revoked"] = True
        self.mapping_path.write_text(json.dumps(doc), encoding="utf-8")
        response = self._call(adapter=adapter)
        self.assertEqual(response["error"]["code"], -32001, response)
        self.assertEqual(response["error"]["data"]["reason"], "grant_revoked")

    def test_cross_work_snapshot_denied(self):
        other = self.handoff.build_snapshot(
            self.actor("os:olga"), {"request_id": "R1", "work_id": "W2"}, NOW
        )
        response = self._call(arguments={"snapshot_id": other["snapshot_id"]})
        self.assertEqual(response["error"]["code"], -32003, response)
        self.assertEqual(response["error"]["data"]["reason"], "handoff_access_denied")
        self.assertNotIn("result", response)

    def test_notifications_are_not_answered_or_executed(self):
        self.assertIsNone(
            self.adapter.handle(
                {"jsonrpc": "2.0", "method": "notifications/initialized"}
            )
        )
        self.assertIsNone(
            self.adapter.handle(
                {
                    "jsonrpc": "2.0", "method": "tools/call",
                    "params": {
                        "name": "read_handoff_snapshot",
                        "arguments": {"snapshot_id": self.snapshot["snapshot_id"]},
                    },
                }
            )
        )

    def test_initialize_needs_no_identity_but_tools_do(self):
        anonymous = HandoffMcpAdapter(
            self.store, StaticIdentityProvider(None), now_fn=lambda: NOW
        )
        response = anonymous.handle(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        )
        self.assertIn("result", response, response)

    def test_expired_principal_is_unauthorized(self):
        expired = HandoffMcpAdapter(
            self.store,
            StaticIdentityProvider(self.actor("os:reader")),
            now_fn=lambda: "2031-01-01T00:00:00Z",
        )
        response = self._call(adapter=expired)
        self.assertEqual(response["error"]["code"], -32001, response)
        self.assertEqual(response["error"]["data"]["reason"], "grant_expired")
        self.assertEqual(response["error"]["data"]["layer"], "principal")

    def test_cross_principal_without_grant_denied(self):
        adapter = HandoffMcpAdapter(
            self.store,
            StaticIdentityProvider(self.actor("os:rhea")),
            now_fn=lambda: NOW,
        )
        response = self._call(adapter=adapter)
        self.assertEqual(response["error"]["data"]["reason"], "handoff_access_denied")
        self.assertNotIn("result", response)

    def test_malformed_and_unknown_requests(self):
        cases = [
            (["not", "an", "object"], -32600),
            ({"id": 1, "method": "tools/list"}, -32600),  # no jsonrpc marker
            ({"jsonrpc": "2.0", "id": 1, "method": "no/such", "params": {}}, -32601),
            (
                {
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "write_anything", "arguments": {}},
                },
                -32602,
            ),
            (
                {
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "read_handoff_snapshot", "arguments": {"offset": 0}},
                },
                -32602,
            ),
            (
                {
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {
                        "name": "read_handoff_snapshot",
                        "arguments": {"snapshot_id": self.snapshot["snapshot_id"], "offset": "1"},
                    },
                },
                -32602,
            ),
            (
                {
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {
                        "name": "read_handoff_snapshot",
                        "arguments": {"snapshot_id": self.snapshot["snapshot_id"], "limit": 0},
                    },
                },
                -32602,
            ),
        ]
        for message, code in cases:
            with self.subTest(message=str(message)[:60]):
                response = self.adapter.handle(message)
                self.assertEqual(response["error"]["code"], code, response)

    def test_pagination_through_adapter(self):
        payload = self._text_payload(
            self._call(
                arguments={
                    "snapshot_id": self.snapshot["snapshot_id"],
                    "offset": 1,
                    "limit": 1,
                }
            )
        )
        self.assertEqual(payload["page"], {"offset": 1, "limit": 1, "total": 1})
        self.assertEqual(payload["content"]["execution"], [])

    def test_stdio_round_trip_in_process(self):
        stdin = io.StringIO(
            "\n".join(
                [
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                    json.dumps(
                        {
                            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                            "params": {
                                "name": "read_handoff_snapshot",
                                "arguments": {"snapshot_id": self.snapshot["snapshot_id"]},
                            },
                        }
                    ),
                    "this is not json",
                ]
            )
            + "\n"
        )
        stdout = io.StringIO()
        self.adapter.serve_stdio(stdin, stdout)
        lines = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "factorist-handoff")
        payload = json.loads(lines[1]["result"]["content"][0]["text"])
        self.assertEqual(payload["digest"], self.snapshot["digest"])
        self.assertEqual(lines[2]["error"]["code"], -32700)

    def test_stdio_subprocess_round_trip(self):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        requests = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps(
                    {
                        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {
                            "name": "read_handoff_snapshot",
                            "arguments": {"snapshot_id": self.snapshot["snapshot_id"]},
                        },
                    }
                ),
            ]
        ) + "\n"
        result = subprocess.run(
            [
                sys.executable, "-m", "factorist.handoff_mcp",
                "--db", str(self.db),
                "--mapping", str(self.mapping_path),
                "--external-id", "os:reader",
                "--now", "2026-01-01T12:00:00Z",  # within 24h grant (P12-RM11)
            ],
            input=requests, capture_output=True, text=True, env=env, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        payload = json.loads(lines[1]["result"]["content"][0]["text"])
        self.assertEqual(payload["digest"], self.snapshot["digest"])


if __name__ == "__main__":
    unittest.main()
