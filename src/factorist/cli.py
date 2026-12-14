"""Command-line boundary for the durable request store (P01).

Identity is resolved from the operator mapping by external ID
(default: the current OS user, standing in for a protected session).
No command accepts a principal/role/grant claim in its payload.

Exit codes: 0 success, 2 rejection (JSON ``{"ok": false, ...}`` on
stdout), 1 usage/IO errors. Results are single-line JSON documents.
"""

import argparse
import getpass
import json
import sqlite3
import sys
from datetime import datetime, timezone

from .context import ContextService
from .contextist_adapter import ContextistAdapter, ContextistAdapterError
from .store import (
    RequestStore,
    StoreError,
    UnknownPrincipal,
    load_mapping,
    resolve_principal,
)


def _now():
    return datetime.now(timezone.utc)


def _emit(document, code):
    print(json.dumps(document, sort_keys=True))
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(prog="factorist", description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, help="path to the SQLite request store")
    parser.add_argument("--mapping", required=True, help="operator principal mapping JSON")
    parser.add_argument(
        "--external-id",
        default=getpass.getuser(),
        help="authenticated external identity (default: current OS user)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    create = sub.add_parser("create-request", help="create a request durably")
    create.add_argument("--command-id", required=True)
    create.add_argument("--request-id", required=True)
    create.add_argument("--product", required=True)
    create.add_argument("--title", required=True)
    create.add_argument("--expected-version", type=int, default=0)
    create.add_argument("--correlation-id", default=None)
    create.add_argument("--reason", default=None)

    read = sub.add_parser("read", help="read a request by ID at its recorded sequence")
    read.add_argument("--request-id", required=True)

    register = sub.add_parser("register-source", help="register one immutable source revision")
    register.add_argument("--command-id", required=True)
    register.add_argument("--source-id", required=True)
    register.add_argument("--product", required=True)
    register.add_argument("--scope-type", required=True)
    register.add_argument("--scope-id", default=None)
    register.add_argument("--locator", required=True)
    register.add_argument("--digest", required=True)
    register.add_argument("--authority", required=True)
    register.add_argument("--custodian", required=True)
    register.add_argument("--selector", default=None)
    register.add_argument("--effective-from", default=None)
    register.add_argument("--supersedes-revision", type=int, default=0)
    register.add_argument("--reason", default=None)

    init_ctx = sub.add_parser("initialize-context", help="initialize Contextist work and link it")
    init_ctx.add_argument("--command-id", required=True)
    init_ctx.add_argument("--request-id", required=True)
    init_ctx.add_argument("--product", required=True)
    init_ctx.add_argument("--contextist-work", required=True)
    init_ctx.add_argument("--title", default=None)

    retrieve = sub.add_parser("retrieve-context", help="retrieve revision-bound authoritative context")
    retrieve.add_argument("--request-id", required=True)

    for name in ("--contextist-bin", "--contextist-db", "--contextist-policy", "--sources-root"):
        parser.add_argument(name, default=None)
    # Also accept adapter flags after the subcommand (either position).
    for subparser in (init_ctx, retrieve):
        for name in ("--contextist-bin", "--contextist-db", "--contextist-policy", "--sources-root"):
            subparser.add_argument(name, default=argparse.SUPPRESS)

    args = parser.parse_args(argv)
    now = _now()
    try:
        mapping = load_mapping(args.mapping)
    except (OSError, ValueError, KeyError) as exc:
        return _emit({"ok": False, "code": "invalid_mapping", "detail": str(exc)}, 2)
    except StoreError as exc:
        return _emit({"ok": False, "code": exc.code, "detail": exc.detail, **exc.fields}, 2)

    if hasattr(args, "command_id"):
        audit_command = args.command_id
    elif args.command == "retrieve-context":
        audit_command = f"retrieve:{args.request_id}"
    else:
        audit_command = f"read:{args.request_id}"
    try:
        store = RequestStore(args.db)
    except StoreError as exc:
        return _emit({"ok": False, "code": exc.code, "detail": exc.detail, **exc.fields}, 2)
    except sqlite3.Error as exc:
        return _emit({"ok": False, "code": "store_error", "detail": str(exc)}, 1)
    try:
        try:
            actor = resolve_principal(mapping, args.external_id)
        except UnknownPrincipal:
            store.audit_external_denial(
                args.external_id, audit_command, UnknownPrincipal.code, now
            )
            raise
        if args.command == "create-request":
            outcome = store.create_request(
                actor,
                args.command_id,
                {
                    "request_id": args.request_id,
                    "product_id": args.product,
                    "title": args.title,
                },
                now,
                expected_version=args.expected_version,
                correlation_id=args.correlation_id,
                reason=args.reason,
            )
        elif args.command == "read":
            outcome = store.get_request(actor, args.request_id, now)
        elif args.command == "register-source":
            outcome = store.register_source(
                actor,
                args.command_id,
                {
                    "source_id": args.source_id,
                    "product_id": args.product,
                    "scope_type": args.scope_type,
                    "scope_id": args.scope_id,
                    "locator": args.locator,
                    "digest": args.digest,
                    "authority_class": args.authority,
                    "custodian": args.custodian,
                    "selector": args.selector,
                    "effective_from": args.effective_from,
                    "supersedes_revision": args.supersedes_revision,
                },
                now,
                reason=args.reason,
            )
        else:
            adapter_flags = [
                args.contextist_bin,
                args.contextist_db,
                args.contextist_policy,
                args.sources_root,
            ]
            if any(adapter_flags) and not all(adapter_flags):
                return _emit(
                    {"ok": False, "code": "adapter_not_configured",
                     "detail": "contextist bin/db/policy and sources root must be set together"},
                    2,
                )
            configured = all(adapter_flags)
            if args.command == "initialize-context" and not configured:
                return _emit(
                    {"ok": False, "code": "adapter_not_configured",
                     "detail": "contextist bin/db/policy and sources root are required"},
                    2,
                )
            adapter = (
                ContextistAdapter(args.contextist_bin, args.contextist_db, args.contextist_policy)
                if configured
                else None
            )
            service = ContextService(store, adapter, args.sources_root or ".")
            if args.command == "initialize-context":
                outcome = service.initialize_work_context(
                    actor,
                    args.command_id,
                    {
                        "request_id": args.request_id,
                        "product_id": args.product,
                        "contextist_work_id": args.contextist_work,
                        "title": args.title,
                    },
                    now,
                )
            else:
                outcome = service.retrieve_context(actor, args.request_id, now)
    except ContextistAdapterError as exc:
        return _emit({"ok": False, "code": exc.code, "detail": exc.detail}, 2)
    except StoreError as exc:
        return _emit({"ok": False, "code": exc.code, "detail": exc.detail, **exc.fields}, 2)
    except sqlite3.Error as exc:
        return _emit({"ok": False, "code": "store_error", "detail": str(exc)}, 1)
    finally:
        store.close()
    return _emit({"ok": True, **outcome}, 0)


if __name__ == "__main__":
    sys.exit(main())
