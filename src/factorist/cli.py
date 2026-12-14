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

    args = parser.parse_args(argv)
    now = _now()
    try:
        mapping = load_mapping(args.mapping)
    except (OSError, ValueError, KeyError) as exc:
        return _emit({"ok": False, "code": "invalid_mapping", "detail": str(exc)}, 2)
    except StoreError as exc:
        return _emit({"ok": False, "code": exc.code, "detail": exc.detail, **exc.fields}, 2)

    audit_command = (
        args.command_id if args.command == "create-request" else f"read:{args.request_id}"
    )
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
        else:
            outcome = store.get_request(actor, args.request_id, now)
    except StoreError as exc:
        return _emit({"ok": False, "code": exc.code, "detail": exc.detail, **exc.fields}, 2)
    except sqlite3.Error as exc:
        return _emit({"ok": False, "code": "store_error", "detail": str(exc)}, 1)
    finally:
        store.close()
    return _emit({"ok": True, **outcome}, 0)


if __name__ == "__main__":
    sys.exit(main())
