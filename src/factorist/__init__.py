"""Factorist product runtime (P01+).

The product boundary lives here, separate from the F01-F12 test
hosts under ``tests/``. Test hosts are never imported as privileged
runtime code.
"""

from .admission import AdmissionService, AllocistAdapter
from .approvals import ApprovalService
from .context import ContextService
from .contextist_adapter import ContextistAdapter, ContextistAdapterError
from .conversation import ConversationService, ScriptedParticipant
from .execution import DelegistAdapter, ExecutionService
from .store import (
    AdmissionDenied,
    AdvisoryMode,
    ChangedPayload,
    DependenciesUnmet,
    DuplicateRequest,
    Forbidden,
    GrantExpired,
    GrantRevoked,
    InvalidPayload,
    NotFound,
    PlanRejected,
    PrerequisiteMissing,
    ProposalRejected,
    RequestExists,
    RequestStore,
    ResolvedPrincipal,
    SchemaIncompatible,
    SelectorMismatch,
    SelfReview,
    StaleVersion,
    StoreError,
    UnknownPrincipal,
    UnsupportedMode,
    load_mapping,
    resolve_principal,
)

__version__ = "0.1.0"

__all__ = [
    "AdmissionDenied",
    "AdmissionService",
    "AdvisoryMode",
    "AllocistAdapter",
    "ApprovalService",
    "ChangedPayload",
    "ContextService",
    "ContextistAdapter",
    "ContextistAdapterError",
    "ConversationService",
    "DelegistAdapter",
    "ExecutionService",
    "DependenciesUnmet",
    "DuplicateRequest",
    "PlanRejected",
    "PrerequisiteMissing",
    "ScriptedParticipant",
    "SelfReview",
    "Forbidden",
    "GrantExpired",
    "GrantRevoked",
    "InvalidPayload",
    "NotFound",
    "ProposalRejected",
    "RequestExists",
    "RequestStore",
    "ResolvedPrincipal",
    "SchemaIncompatible",
    "SelectorMismatch",
    "StaleVersion",
    "StoreError",
    "UnknownPrincipal",
    "UnsupportedMode",
    "load_mapping",
    "resolve_principal",
]
