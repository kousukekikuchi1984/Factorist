"""Factorist product runtime (P01+).

The product boundary lives here, separate from the F01-F12 test
hosts under ``tests/``. Test hosts are never imported as privileged
runtime code.
"""

from .context import ContextService
from .contextist_adapter import ContextistAdapter, ContextistAdapterError
from .store import (
    ChangedPayload,
    Forbidden,
    GrantExpired,
    GrantRevoked,
    InvalidPayload,
    NotFound,
    RequestExists,
    RequestStore,
    ResolvedPrincipal,
    SchemaIncompatible,
    StaleVersion,
    StoreError,
    UnknownPrincipal,
    load_mapping,
    resolve_principal,
)

__version__ = "0.1.0"

__all__ = [
    "ChangedPayload",
    "ContextService",
    "ContextistAdapter",
    "ContextistAdapterError",
    "Forbidden",
    "GrantExpired",
    "GrantRevoked",
    "InvalidPayload",
    "NotFound",
    "RequestExists",
    "RequestStore",
    "ResolvedPrincipal",
    "SchemaIncompatible",
    "StaleVersion",
    "StoreError",
    "UnknownPrincipal",
    "load_mapping",
    "resolve_principal",
]
