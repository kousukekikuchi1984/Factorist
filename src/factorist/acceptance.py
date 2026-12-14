"""Independent acceptance and Contextist knowledge sync (P08).

Acceptance is a separate grant from planning, run authorization,
and verification: the launcher and the verifier can never accept
their own work. After acceptance, evidence and a checkpoint are
synced to Contextist with deterministic, idempotent commands; an
interrupted sync stays pending and retries without duplicating
observations or dispatches. No source is superseded or mutated by
acceptance — the published specification is preserved.
"""

from .contextist_adapter import ContextistAdapterError
from .store import NotFound


class AcceptanceService:
    def __init__(self, store, adapter=None):
        self.store = store
        self.adapter = adapter

    def accept(self, actor, command_id, attempt_id, verification_id, now, reason=None):
        return self.store.accept_attempt(
            actor,
            command_id,
            {"attempt_id": attempt_id, "verification_id": verification_id},
            now,
            reason=reason,
        )

    def get_acceptance_by_attempt(self, actor, attempt_id, now):
        return self.store.get_acceptance_by_attempt(actor, attempt_id, now)

    def _sync_pending(self, actor, acceptance):
        link = self.store.get_context_link(acceptance["request_id"])
        if link is None or self.adapter is None:
            return False
        work_id = link["contextist_work_id"]
        acceptance_id = acceptance["acceptance_id"]
        evidence_id = f"acceptance-{acceptance_id}"
        observation_id = f"{evidence_id}-observation"
        checkpoint_text = (
            f"Attempt {acceptance['attempt_id']} accepted "
            f"({acceptance_id}); release disabled pending separate authorization."
        )

        def evidence_done():
            try:
                self.adapter.read_evidence(work_id, evidence_id)
                return True
            except ContextistAdapterError:
                return False

        def observation_done():
            read_result = self.adapter.read(work_id)
            rows = (read_result.get("supplemental") or {}).get("observations") or []
            return any(row.get("?observation") == observation_id for row in rows)

        def checkpoint_done():
            read_result = self.adapter.read(work_id)
            checkpoint = (read_result.get("mandatory") or {}).get("checkpoint") or {}
            return acceptance_id in str(checkpoint.get("?nextStep", ""))

        # Each step checks current state first: a retry after a partial
        # sync resumes instead of conflicting with Contextist receipts.
        if not evidence_done():
            head = self.adapter.read(work_id)["head"]
            self.adapter.commit(
                work_id,
                head,
                f"sync-{acceptance_id}-evidence",
                {
                    "type": "register_evidence",
                    "id": evidence_id,
                    "source": (
                        f"factorist:attempt/{acceptance['attempt_id']}"
                        f"/tree/sha256:{acceptance['tree_digest']}"
                    ),
                },
            )
        if not observation_done():
            head = self.adapter.read(work_id)["head"]
            self.adapter.commit(
                work_id,
                head,
                f"sync-{acceptance_id}-observation",
                {
                    "type": "record_observation",
                    "id": observation_id,
                    "text": (
                        f"Accepted attempt {acceptance['attempt_id']} "
                        f"(verification {acceptance['verification_id']}); "
                        "release remains disabled."
                    ),
                    "category": "progress",
                    "evidence": evidence_id,
                },
            )
        if not checkpoint_done():
            head = self.adapter.read(work_id)["head"]
            self.adapter.commit(
                work_id,
                head,
                f"sync-{acceptance_id}-checkpoint",
                {
                    "type": "save_checkpoint",
                    "id": "acceptance",
                    "next_step": checkpoint_text,
                },
            )
        return True

    def accept_and_sync(self, actor, command_id, attempt_id, verification_id, now, reason=None):
        acceptance = self.accept(actor, command_id, attempt_id, verification_id, now, reason=reason)
        return {**acceptance, **self.sync_acceptance(actor, acceptance["acceptance_id"], now)}

    def sync_acceptance(self, actor, acceptance_id, now):
        """Deliver (or retry) the Contextist sync for one acceptance."""
        acceptance = self.store.get_acceptance(actor, acceptance_id, now)
        pending = [
            op
            for op in self.store.list_pending_operations()
            if op["operation_type"] == "contextist_acceptance_sync"
            and op["request_id"] == acceptance["request_id"]
        ]
        if pending and pending[0]["status"] == "delivered":
            return {"acceptance_id": acceptance_id, "synced": True, "replayed": True}
        try:
            synced = self._sync_pending(actor, acceptance)
        except ContextistAdapterError as exc:
            return {
                "acceptance_id": acceptance_id,
                "synced": False,
                "sync_error": exc.code,
            }
        if not synced:
            return {"acceptance_id": acceptance_id, "synced": False, "sync_error": "not_configured"}
        self.store.mark_acceptance_synced(actor, acceptance_id, now)
        return {"acceptance_id": acceptance_id, "synced": True, "replayed": False}
