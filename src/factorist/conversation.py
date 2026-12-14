"""Conversation and evidence-backed alternatives (P03).

A reasoning participant is an interchangeable input: it receives an
authorized, scoped evidence bundle (from P02 retrieval) and returns
claims, uncertainties, impacts, and proposals. The service validates
the returned structure and every citation against the bundle —
fabricated citations and state-mutating keys are rejected — then
records the proposal as an immutable, inspectable artifact.

Model output can never mutate approval state: this layer has no
approve/dispatch operation at all. Proposals are stored in state
``proposed``; only later, separately authorized human commands
(P04+) can act on them.
"""

import copy
import hashlib
import json
import re

from .context import ContextService
from .store import ProposalRejected, StoreError, authorize

FORBIDDEN_KEYS = {
    "approve", "approval", "approved", "dispatch", "state", "decision",
    "grant", "execute", "action", "status",
}
MAX_PROPOSAL_BYTES = 65536


class ScriptedParticipant:
    """Deterministic offline participant for the trial request."""

    participant_id = "scripted"

    def analyze(self, bundle):
        question = (bundle.get("question") or "").lower()
        citations = bundle.get("citations") or []

        def full_text(citation):
            return citation.get("text") or citation.get("excerpt") or ""

        # Match on the full source text when available (excerpts are
        # truncated); mandatory and specification authorities both count.
        mandatory_full = [
            c
            for c in citations
            if c.get("authority_class") in ("mandatory", "specification")
            and re.search(r"\bfull\b", full_text(c), re.IGNORECASE)
            and re.search(r"\b(40|64)\b", full_text(c))
        ]
        claims = []
        uncertainties = []
        impacts = []
        proposals = []
        open_questions = []

        def ref(citation):
            return {"source_id": citation["source_id"], "revision": citation["revision"]}

        if "12" in question or "short" in question:
            if mandatory_full:
                rule_refs = [ref(rule) for rule in mandatory_full]
                for rule in mandatory_full:
                    claims.append(
                        {
                            "text": (
                                "Registered mandatory rule requires full 40/64-character "
                                f"commit identities; storing 12-character IDs conflicts "
                                f"with {rule['source_id']}@{rule['revision']}."
                            ),
                            "citations": [ref(rule)],
                        }
                    )
                impacts.append("Manifest storage format and fetch resolution")
                impacts.append("Validator length/case checks")
                open_questions.append(
                    "Should reviewers get an opt-in display summary, "
                    "or is the current full-ID CLI output acceptable?"
                )
                proposals = [
                    {
                        "id": "keep-current-cli",
                        "title": "Keep full-ID storage and the current CLI",
                        "tradeoffs": [
                            "No storage change and no identity risk",
                            "Review tables stay wide",
                        ],
                        "citations": rule_refs,
                    },
                    {
                        "id": "store-prefixes",
                        "title": "Store 12-character commit IDs",
                        "tradeoffs": [
                            "Smaller records",
                            "Conflicts with the mandatory full-ID rule",
                            "Ambiguous identity; fetch resolution would need pinning rules",
                        ],
                        "citations": rule_refs,
                    },
                    {
                        "id": "display-summary",
                        "title": "Add an opt-in display summary (storage unchanged)",
                        "tradeoffs": [
                            "Compact review tables with stable storage",
                            "Display prefixes may collide and must never select identity",
                        ],
                        "citations": rule_refs,
                    },
                ]
            else:
                uncertainties.append(
                    "No mandatory full-ID rule was found in the evidence bundle."
                )
                open_questions.append(
                    "Which registered source governs commit ID length?"
                )
                proposals = [
                    {
                        "id": "keep-current-cli",
                        "title": "Keep full-ID storage and the current CLI",
                        "tradeoffs": ["No storage change pending the governing rule"],
                        "citations": [],
                    },
                    {
                        "id": "display-summary",
                        "title": "Add an opt-in display summary (storage unchanged)",
                        "tradeoffs": ["Compact review tables with stable storage"],
                        "citations": [],
                    },
                ]
        else:
            claims.append(
                {
                    "text": (
                        f"Evidence bundle contains {len(citations)} verified "
                        "citation(s) for this question."
                    ),
                    "citations": [ref(c) for c in citations],
                }
            )
            if not citations:
                uncertainties.append("No verified citations were available.")
                open_questions.append(
                    "Which registered source should govern this question?"
                )

        if bundle.get("status") == "blocked":
            blockers = ", ".join(bundle.get("blockers") or [])
            uncertainties.append(
                f"Mandatory evidence is blocked: {blockers or 'unknown'}."
            )
            open_questions.append(
                "Restore the blocked mandatory source(s) before deciding."
            )

        return {
            "claims": claims,
            "uncertainties": uncertainties,
            "impacts": impacts,
            "proposals": proposals,
            "open_questions": open_questions,
        }


def validate_proposal(proposal, bundle):
    """Reject malformed, fabricated, or state-mutating participant output."""
    if not isinstance(proposal, dict):
        raise ProposalRejected("participant output must be an object")
    try:
        serialized = json.dumps(proposal, sort_keys=True)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ProposalRejected(f"participant output is not JSON-serializable: {exc}") from exc
    if len(serialized.encode("utf-8")) > MAX_PROPOSAL_BYTES:
        raise ProposalRejected("participant output exceeds the maximum proposal size")
    # JSON round-trip: tuples become lists and cannot smuggle keys past walk().
    proposal = json.loads(serialized)
    allowed_top = {"claims", "uncertainties", "impacts", "proposals", "open_questions"}
    unknown = set(proposal) - allowed_top
    if unknown:
        raise ProposalRejected(f"unknown proposal fields: {sorted(unknown)}")

    def walk(node):
        if isinstance(node, dict):
            bad = FORBIDDEN_KEYS & set(node)
            if bad:
                raise ProposalRejected(
                    f"state-mutating keys are not accepted from model output: {sorted(bad)}"
                )
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)

    try:
        walk(proposal)
    except RecursionError as exc:
        raise ProposalRejected("participant output is nested too deeply") from exc
    known = {
        (c["source_id"], c["revision"]) for c in bundle.get("citations") or []
    }

    def check_citations(refs, where):
        if not isinstance(refs, list):
            raise ProposalRejected(f"{where}.citations must be a list")
        for ref in refs:
            if not isinstance(ref, dict) or set(ref) != {"source_id", "revision"}:
                raise ProposalRejected(f"{where} has a malformed citation: {ref!r}")
            if not isinstance(ref["source_id"], str) or not isinstance(
                ref["revision"], int
            ) or isinstance(ref["revision"], bool):
                raise ProposalRejected(f"{where} has a malformed citation: {ref!r}")
            if (ref["source_id"], ref["revision"]) not in known:
                raise ProposalRejected(
                    f"fabricated citation {ref['source_id']}@{ref['revision']} in {where}"
                )

    claims = proposal.get("claims", [])
    if not isinstance(claims, list):
        raise ProposalRejected("claims must be a list")
    for index, claim in enumerate(claims):
        if (
            not isinstance(claim, dict)
            or not isinstance(claim.get("text"), str)
            or not claim["text"].strip()
            or len(claim["text"]) > 2000
        ):
            raise ProposalRejected(f"claims[{index}] must carry text of at most 2000 chars")
        check_citations(claim.get("citations", []), f"claims[{index}]")
    for field in ("uncertainties", "impacts", "open_questions"):
        values = proposal.get(field, [])
        if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
            raise ProposalRejected(f"{field} must be a list of strings")
    proposals = proposal.get("proposals", [])
    if not isinstance(proposals, list):
        raise ProposalRejected("proposals must be a list")
    for index, item in enumerate(proposals):
        if not isinstance(item, dict):
            raise ProposalRejected(f"proposals[{index}] must be an object")
        for field in ("id", "title"):
            if (
                not (isinstance(item.get(field), str) and item[field].strip())
                or len(item[field]) > 200
            ):
                raise ProposalRejected(f"proposals[{index}].{field} is required (max 200 chars)")
        tradeoffs = item.get("tradeoffs", [])
        if not isinstance(tradeoffs, list) or not all(
            isinstance(v, str) for v in tradeoffs
        ):
            raise ProposalRejected(f"proposals[{index}].tradeoffs must be strings")
        check_citations(item.get("citations", []), f"proposals[{index}]")
    return proposal


class ConversationService:
    def __init__(self, store, context_service, participants=None):
        self.store = store
        self.context = context_service
        self.participants = participants or {"scripted": ScriptedParticipant()}

    def register_participant(self, participant_id, participant):
        self.participants[participant_id] = participant

    def post_message(self, actor, command_id, payload, now, reason=None):
        return self.store.post_message(actor, command_id, payload, now, reason=reason)

    def analyze(self, actor, command_id, payload, now, reason=None):
        """Run a reasoning participant over scoped evidence; store the proposal.

        The participant receives only the authorized retrieval bundle.
        Its output is validated (structure + citations + no
        state-mutating keys) before anything is recorded. A ledger
        hit for (principal, command ID) returns the stored proposal
        without re-running retrieval or the participant.
        """
        request_id = payload.get("request_id")
        participant_id = payload.get("participant") or "scripted"
        prior = self.store.find_command_outcome(actor, command_id)
        if prior is not None:
            proposal_id = f"proposal-{prior['outcome_sequence']}"
            stored = self.store.get_proposal(actor, proposal_id, now)
            try:
                authorize(actor, "analyze", stored["product_id"], now)
            except StoreError as exc:
                raise self.store._deny(actor, command_id, now, exc) from exc
            if (
                stored["request_id"] != request_id
                or stored["question"] != (payload.get("question") or "")
                or stored["participant_id"] != participant_id
            ):
                raise self.store._deny(
                    actor, command_id, now,
                    ProposalRejected(
                        "command already used with a changed analysis request"
                    ),
                )
            return {
                "proposal_id": proposal_id,
                "request_id": stored["request_id"],
                "state": stored["state"],
                "sequence": prior["outcome_sequence"],
                "replayed": True,
            }
        participant = self.participants.get(participant_id)
        if participant is None:
            raise self.store._deny(
                actor, command_id, now,
                ProposalRejected(f"unknown reasoning participant {participant_id!r}"),
            )
        bundle_result = self.context.retrieve_context(
            actor, request_id, now, include_full_text=True
        )
        bundle = {
            "request_id": request_id,
            "product_id": bundle_result["product_id"],
            "question": payload.get("question") or "",
            "status": bundle_result["status"],
            "citations": bundle_result["citations"],
            "omissions": bundle_result["omissions"],
            "blockers": bundle_result["blockers"],
            "contextist": bundle_result.get("contextist"),
        }
        # Snapshot evidence/digest from the pristine bundle; the
        # participant receives a deep copy it cannot poison.
        pristine_citations = copy.deepcopy(bundle["citations"])
        bundle_digest = hashlib.sha256(
            json.dumps(bundle, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        raw = participant.analyze(copy.deepcopy(bundle))
        try:
            proposal = validate_proposal(raw, {"citations": pristine_citations})
        except ProposalRejected as exc:
            raise self.store._deny(actor, command_id, now, exc) from exc
        return self.store.record_proposal(
            actor,
            command_id,
            {
                "request_id": request_id,
                "product_id": bundle_result["product_id"],
                "participant_id": participant_id,
                "question": bundle["question"],
                "bundle_digest": bundle_digest,
                "omissions": bundle_result["omissions"],
                "blockers": bundle_result["blockers"],
                "proposal": proposal,
                # Persist excerpts only; full text stays transient in
                # the bundle (bound via bundle_digest), not in the store.
                "evidence_snapshot": [
                    {k: v for k, v in citation.items() if k != "text"}
                    for citation in pristine_citations
                ],
            },
            now,
            reason=reason,
        )

    def show_proposal(self, actor, proposal_id, now):
        return self.store.get_proposal(actor, proposal_id, now)
