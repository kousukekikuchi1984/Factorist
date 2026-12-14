"""Protected adapter for the pinned Contextist CLI (P02).

The adapter is the only product code that talks to Contextist. It
runs the pinned binary as a subprocess with the agent protocol over
stdio. The policy file and database path are host-side configuration:
they are never accepted from command payloads, never exposed to
workers, and never returned in results. Replies are validated
structurally; component error codes are preserved on
``ContextistAdapterError``.
"""

import json
import os
import subprocess


class ContextistAdapterError(Exception):
    def __init__(self, code, detail=""):
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


class ContextistAdapter:
    def __init__(self, binary, db_path, policy_path):
        self.binary = str(binary)
        self.db_path = str(db_path)
        self.policy_path = str(policy_path)

    def call(self, operation):
        message = {"protocol": 1, "operation": operation}
        try:
            result = subprocess.run(
                [self.binary, "agent", self.db_path, self.policy_path],
                input=json.dumps(message),
                capture_output=True,
                text=True,
                env={"PATH": os.environ.get("PATH", "")},
                timeout=30,
            )
        except FileNotFoundError as exc:
            raise ContextistAdapterError(
                "adapter_binary_missing", "Contextist binary not found"
            ) from exc
        except PermissionError as exc:
            raise ContextistAdapterError(
                "adapter_binary_unexecutable", "Contextist binary is not executable"
            ) from exc
        except UnicodeDecodeError as exc:
            raise ContextistAdapterError(
                "adapter_protocol_error", "Contextist reply is not valid UTF-8 text"
            ) from exc
        except OSError as exc:
            raise ContextistAdapterError(
                "adapter_io_error", f"failed to run Contextist binary: {exc}"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise ContextistAdapterError("adapter_timeout", "Contextist call timed out") from exc
        try:
            reply = json.loads(result.stdout)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ContextistAdapterError(
                "adapter_protocol_error",
                f"Contextist reply is not JSON (exit {result.returncode})",
            ) from exc
        if not isinstance(reply, dict):
            raise ContextistAdapterError(
                "adapter_protocol_error", "Contextist reply is not a JSON object"
            )
        # A structured component error wins over stderr noise.
        error = reply.get("error")
        if isinstance(error, dict) and error.get("code"):
            raise ContextistAdapterError(
                error["code"],
                error.get("message", f"Contextist rejected {operation.get('op')}"),
            )
        if reply.get("ok") is not True or result.returncode != 0:
            detail = (result.stderr or "").strip() or f"Contextist rejected {operation.get('op')}"
            raise ContextistAdapterError("adapter_rejected", detail)
        result_body = reply.get("result")
        if not isinstance(result_body, dict):
            raise ContextistAdapterError(
                "adapter_protocol_error", "Contextist reply is missing its result object"
            )
        return result_body

    def _head(self, result_body):
        head = result_body.get("head")
        if not isinstance(head, dict) or "revision" not in head or "generation" not in head:
            raise ContextistAdapterError(
                "adapter_protocol_error", "Contextist reply is missing its head object"
            )
        return head

    def initialize(self, work_id, title, command_id):
        return self._head(
            self.call(
                {
                    "op": "initialize",
                    "work": work_id,
                    "title": title,
                    "command_id": command_id,
                }
            )
        )

    def read(self, work_id, supplemental_limit=100):
        return self.call(
            {"op": "read", "work": work_id, "supplemental_limit": supplemental_limit}
        )

    def read_evidence(self, work_id, evidence_id):
        return self.call(
            {"op": "read_evidence", "work": work_id, "id": evidence_id}
        )

    def commit(self, work_id, expected, command_id, change):
        return self._head(
            self.call(
                {
                    "op": "commit",
                    "work": work_id,
                    "expected": expected,
                    "command_id": command_id,
                    "change": change,
                }
            )
        )
