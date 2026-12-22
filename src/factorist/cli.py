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
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .acceptance import AcceptanceService
from .admission import AdmissionService, AllocistAdapter
from .approvals import ApprovalService
from .oracle import VerificationService
from .context import ContextService
from .contextist_adapter import ContextistAdapter, ContextistAdapterError
from .conversation import ConversationService
from .execution import DelegistAdapter, ExecutionService
from .measurements import MeasurementService
from .operations import OperationsService
from .store import (
    RequestStore,
    StoreError,
    UnknownPrincipal,
    load_mapping,
    resolve_principal,
)


def _now():
    return datetime.now(timezone.utc)


def _validate_catalog(catalog):
    from .store import InvalidPayload

    if not isinstance(catalog, dict) or not catalog:
        raise InvalidPayload("catalog must be a non-empty object keyed by revision")
    for revision, entries in catalog.items():
        if not isinstance(entries, dict) or not entries:
            raise InvalidPayload(f"catalog revision {revision!r} must map agents to entries")
        for agent, entry in entries.items():
            if not isinstance(entry, dict) or not all(
                isinstance(entry.get(key), str) and entry[key].strip()
                for key in ("launcher_agent", "adapter_executable", "adapter_version", "selector")
            ):
                raise InvalidPayload(
                    f"catalog entry {revision}/{agent} needs launcher_agent, "
                    "adapter_executable, adapter_version, selector"
                )


def _load_payload_file(path):
    from .store import InvalidPayload

    target = Path(path)
    try:
        if target.stat().st_size > 1024 * 1024:
            raise InvalidPayload("payload file exceeds 1 MiB")
        return json.loads(target.read_text(encoding="utf-8"))
    except InvalidPayload:
        raise
    except (OSError, ValueError) as exc:
        raise InvalidPayload(f"cannot read payload file: {exc}") from exc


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

    post = sub.add_parser("post-message", help="append one conversation message")
    post.add_argument("--command-id", required=True)
    post.add_argument("--request-id", required=True)
    post.add_argument("--product", required=True)
    post.add_argument("--body", required=True)
    post.add_argument("--proposal-id", default=None)

    analyze = sub.add_parser("analyze", help="run a reasoning participant over scoped evidence")
    analyze.add_argument("--command-id", required=True)
    analyze.add_argument("--request-id", required=True)
    analyze.add_argument("--question", required=True)
    analyze.add_argument("--participant", default="scripted")

    show = sub.add_parser("show-proposal", help="show one stored proposal with its evidence snapshot")
    show.add_argument("--proposal-id", required=True)

    converse = sub.add_parser("converse", help="terminal conversation loop (ask ..., exit)")
    converse.add_argument("--request-id", required=True)
    converse.add_argument("--product", required=True)
    converse.add_argument("--participant", default="scripted")

    for name, help_text in [
        ("create-plan", "create a plan revision from a semantic payload file"),
        ("amend-plan", "amend a plan (new revision) from a semantic payload file"),
    ]:
        subparser = sub.add_parser(name, help=help_text)
        subparser.add_argument("--command-id", required=True)
        subparser.add_argument("--payload-file", required=True)
        subparser.add_argument("--reason", default=None)
    for name, help_text in [
        ("approve-requirement", "approve requirement+specification binding"),
        ("approve-plan", "approve a plan revision"),
        ("reject-plan", "reject a plan revision"),
    ]:
        subparser = sub.add_parser(name, help=help_text)
        subparser.add_argument("--command-id", required=True)
        subparser.add_argument("--plan-id", required=True)
        subparser.add_argument("--reason", default=None)
    approve_run_parser = sub.add_parser("approve-run", help="authorize one work item to run")
    approve_run_parser.add_argument("--command-id", required=True)
    approve_run_parser.add_argument("--plan-id", required=True)
    approve_run_parser.add_argument("--work-id", required=True)
    approve_run_parser.add_argument("--reason", default=None)
    record_pass = sub.add_parser("record-work-pass", help="record a work item pass")
    record_pass.add_argument("--command-id", required=True)
    record_pass.add_argument("--plan-id", required=True)
    record_pass.add_argument("--work-id", required=True)
    record_pass.add_argument("--reason", default=None)
    show_plan = sub.add_parser("show-plan", help="show a plan with grants and work states")
    show_plan.add_argument("--plan-id", required=True)
    check_run = sub.add_parser("check-run-authorization", help="check run authorization for a work item")
    check_run.add_argument("--plan-id", required=True)
    check_run.add_argument("--work-id", required=True)

    admit_parser = sub.add_parser("admit", help="evaluate Allocist routing and reserve the slot (no launch)")
    admit_parser.add_argument("--command-id", required=True)
    admit_parser.add_argument("--payload-file", required=True)
    admit_parser.add_argument("--reason", default=None)
    admit_parser.add_argument("--max-snapshot-age-seconds", type=int, default=None)
    for flag in ("--allocist-bin", "--catalog-file"):
        admit_parser.add_argument(flag, default=argparse.SUPPRESS)
    resume_allowance_parser = sub.add_parser(
        "resume-allowance", help="clear latched allowance pauses for one key"
    )
    resume_allowance_parser.add_argument("--command-id", required=True)
    resume_allowance_parser.add_argument("--allowance-key", required=True)
    resume_allowance_parser.add_argument("--reason", default=None)
    repair_latch_parser = sub.add_parser(
        "repair-allowance-latch", help="record audited repair metadata for a legacy/unbound latch (no clear, no launch)"
    )
    repair_latch_parser.add_argument("--command-id", required=True)
    repair_latch_parser.add_argument("--allowance-key", required=True)
    repair_latch_parser.add_argument("--window-key", required=True)
    repair_latch_parser.add_argument("--reason", required=True)
    repair_latch_parser.add_argument("--policy-revision-digest", default=None)
    repair_latch_parser.add_argument("--scope-id", default=None)
    repair_latch_parser.add_argument("--period-key", default=None)
    for name in ("pause-product", "resume-product"):
        pause_parser = sub.add_parser(name, help=f"{name.split('-')[0]} admission for a product")
        pause_parser.add_argument("--command-id", required=True)
        pause_parser.add_argument("--product", required=True)
        pause_parser.add_argument("--expected-head-sequence", type=int, default=None)
        pause_parser.add_argument("--reason", default=None)
    dashboard_parser = sub.add_parser("dashboard", help="operations dashboard over one window")
    dashboard_parser.add_argument("--product", required=True)
    dashboard_parser.add_argument("--window-start", required=True)
    dashboard_parser.add_argument("--window-end", required=True)
    dashboard_parser.add_argument("--staffed-hours", type=float, default=None)
    dashboard_parser.add_argument("--outcome", default="all")
    drill_parser = sub.add_parser("drill-down", help="trace an aggregate to its source rows")
    drill_parser.add_argument("--metric", required=True)
    drill_parser.add_argument("--product", required=True)
    drill_parser.add_argument("--window-start", required=True)
    drill_parser.add_argument("--window-end", required=True)
    drill_parser.add_argument("--outcome", default="all")
    trace_parser = sub.add_parser("trace-attempt", help="full evidence chain for one attempt")
    trace_parser.add_argument("--attempt-id", required=True)
    convo_parser = sub.add_parser("conversation-view", help="conversation view of one request")
    convo_parser.add_argument("--request-id", required=True)
    show_admission = sub.add_parser("show-admission", help="show one admission")
    show_admission.add_argument("--admission-id", required=True)
    list_evals = sub.add_parser("list-evaluations", help="list evaluations for a request")
    list_evals.add_argument("--request-id", required=True)

    parser.add_argument("--allocist-bin", default=None)
    parser.add_argument("--catalog-file", default=None)
    parser.add_argument("--delegist-bin", default=None)
    parser.add_argument("--target-root", default=None)
    parser.add_argument("--adapter-executable", default=None)
    parser.add_argument("--workspaces-root", default=None)

    execute_parser = sub.add_parser("execute-attempt", help="run one isolated Delegist attempt (offline)")
    execute_parser.add_argument("--command-id", required=True)
    execute_parser.add_argument("--payload-file", required=True)
    execute_parser.add_argument("--reason", default=None)
    execute_parser.add_argument("--max-snapshot-age-seconds", type=int, default=None)
    execute_parser.add_argument(
        "--now", default=None,
        help="synthetic-only trusted clock override (ISO-8601); requires --synthetic; default is the live UTC clock for the launch-boundary freshness recheck",
    )
    execute_parser.add_argument(
        "--synthetic", action="store_true",
        help="explicitly synthetic operation: permits --now and freezes the launch decision clock at the command timestamp",
    )
    for flag in ("--delegist-bin", "--target-root", "--adapter-executable", "--workspaces-root"):
        execute_parser.add_argument(flag, default=argparse.SUPPRESS)
    show_attempt = sub.add_parser("show-attempt", help="show one attempt record")
    show_attempt.add_argument("--attempt-id", required=True)
    stop_attempt = sub.add_parser("stop-attempt", help="request stop for an attempt")
    stop_attempt.add_argument("--command-id", required=True)
    stop_attempt.add_argument("--attempt-id", required=True)
    stop_attempt.add_argument("--reason", default=None)
    contain_parser = sub.add_parser("confirm-containment", help="confirm or fail containment")
    contain_parser.add_argument("--command-id", required=True)
    contain_parser.add_argument("--attempt-id", required=True)
    contain_parser.add_argument("--contained", choices=["true", "false"], required=True)
    contain_parser.add_argument("--reason", default=None)
    inspect_parser = sub.add_parser("inspect-attempt", help="draft inspection facts for an attempt")
    inspect_parser.add_argument("--attempt-id", required=True)
    record_inspection = sub.add_parser("record-inspection", help="record an inspection attestation")
    record_inspection.add_argument("--command-id", required=True)
    record_inspection.add_argument("--attempt-id", required=True)
    record_inspection.add_argument("--inspection-file", required=True)
    record_inspection.add_argument("--reason", default=None)
    reconcile_parser = sub.add_parser("reconcile-attempt", help="reconcile an attempt disposition")
    reconcile_parser.add_argument("--command-id", required=True)
    reconcile_parser.add_argument("--attempt-id", required=True)
    reconcile_parser.add_argument(
        "--disposition",
        choices=["never_started", "accept_outcome", "quarantined"],
        required=True,
    )
    reconcile_parser.add_argument("--reason", default=None)
    for flag in ("--target-root", "--workspaces-root"):
        inspect_parser.add_argument(flag, default=argparse.SUPPRESS)
        reconcile_parser.add_argument(flag, default=argparse.SUPPRESS)
    record_evidence = sub.add_parser(
        "record-reconciliation-evidence",
        help="record one scoped reconciliation evidence reference",
    )
    record_evidence.add_argument("--command-id", required=True)
    record_evidence.add_argument("--payload-file", required=True)
    record_evidence.add_argument("--reason", default=None)
    reconcile_billing = sub.add_parser(
        "reconcile-billing", help="join seven records and settle on match"
    )
    reconcile_billing.add_argument("--command-id", required=True)
    reconcile_billing.add_argument("--attempt-id", required=True)
    reconcile_billing.add_argument(
        "--settle-observed", action="store_true",
        help="P12-RM09: authorize settling measured observed consumption for failed/held work (never acceptance)",
    )
    issue_grant = sub.add_parser(
        "issue-handoff-grant", help="issue a scoped handoff read grant"
    )
    issue_grant.add_argument("--command-id", required=True)
    issue_grant.add_argument("--payload-file", required=True)
    issue_grant.add_argument("--reason", default=None)
    issue_grant.add_argument("--now", default=None)
    revoke_grant = sub.add_parser(
        "revoke-handoff-grant", help="revoke a handoff read grant"
    )
    revoke_grant.add_argument("--command-id", required=True)
    revoke_grant.add_argument("--grant-row-id", required=True)
    revoke_grant.add_argument("--reason", required=True)
    revoke_grant.add_argument("--now", default=None)
    read_handoff = sub.add_parser(
        "read-handoff-snapshot", help="read an approved snapshot under a grant"
    )
    read_handoff.add_argument("--snapshot-id", required=True)
    read_handoff.add_argument("--offset", type=int, default=0)
    read_handoff.add_argument("--limit", type=int, default=None)
    read_handoff.add_argument("--now", default=None)

    verify_parser = sub.add_parser("verify-attempt", help="run the protected oracle on an attempt")
    verify_parser.add_argument("--command-id", required=True)
    verify_parser.add_argument("--attempt-id", required=True)
    verify_parser.add_argument("--reason", default=None)
    show_verification = sub.add_parser("show-verification", help="show one verification run")
    show_verification.add_argument("--verification-id", required=True)
    accept_parser = sub.add_parser("accept-attempt", help="accept an attempt and sync to Contextist")
    accept_parser.add_argument("--command-id", required=True)
    accept_parser.add_argument("--attempt-id", required=True)
    accept_parser.add_argument("--verification-id", required=True)
    accept_parser.add_argument("--reason", default=None)
    sync_parser = sub.add_parser("sync-acceptance", help="retry Contextist sync for an acceptance")
    sync_parser.add_argument("--acceptance-id", required=True)
    show_acceptance = sub.add_parser("show-acceptance", help="show acceptance for an attempt")
    show_acceptance.add_argument("--attempt-id", required=True)
    record_obs = sub.add_parser("record-observation", help="record one measurement observation")
    record_obs.add_argument("--command-id", required=True)
    record_obs.add_argument("--payload-file", required=True)
    record_obs.add_argument("--reason", default=None)
    list_obs = sub.add_parser("list-observations", help="list observations for a request")
    list_obs.add_argument("--request-id", required=True)
    summarize_parser = sub.add_parser("summarize", help="summarize measurements for a product window")
    summarize_parser.add_argument("--product", required=True)
    summarize_parser.add_argument("--window-start", required=True)
    summarize_parser.add_argument("--window-end", required=True)
    summarize_parser.add_argument("--staffed-hours", type=float, default=None)
    for subparser in (verify_parser, accept_parser, sync_parser):
        for flag in ("--contextist-bin", "--contextist-db", "--contextist-policy", "--target-root", "--workspaces-root"):
            subparser.add_argument(flag, default=argparse.SUPPRESS)

    for name in ("--contextist-bin", "--contextist-db", "--contextist-policy", "--sources-root"):
        parser.add_argument(name, default=None)
    # Also accept adapter flags after the subcommand (either position).
    for subparser in (init_ctx, retrieve, analyze, converse):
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
    elif args.command == "show-proposal":
        audit_command = f"proposal:{args.proposal_id}"
    elif args.command == "retrieve-context":
        audit_command = f"retrieve:{args.request_id}"
    elif args.command == "converse":
        audit_command = f"converse:{args.request_id}"
    elif args.command == "show-plan":
        audit_command = f"plan:{args.plan_id}"
    elif args.command == "show-admission":
        audit_command = f"admission:{args.admission_id}"
    elif args.command == "show-attempt":
        audit_command = f"attempt:{args.attempt_id}"
    elif args.command == "inspect-attempt":
        audit_command = f"inspect:{args.attempt_id}"
    elif args.command == "show-verification":
        audit_command = f"verification:{args.verification_id}"
    elif args.command == "sync-acceptance":
        audit_command = f"sync:{args.acceptance_id}"
    elif args.command == "show-acceptance":
        audit_command = f"acceptance-for:{args.attempt_id}"
    elif args.command == "list-observations":
        audit_command = f"observations:{args.request_id}"
    elif args.command == "dashboard":
        audit_command = f"dashboard:{args.product}"
    elif args.command == "drill-down":
        audit_command = f"drill:{args.metric}"
    elif args.command == "trace-attempt":
        audit_command = f"trace:{args.attempt_id}"
    elif args.command == "conversation-view":
        audit_command = f"conversation:{args.request_id}"
    elif args.command == "summarize":
        audit_command = f"summarize:{args.product}"
    elif args.command == "list-evaluations":
        audit_command = f"evaluations:{args.request_id}"
    elif args.command == "check-run-authorization":
        audit_command = f"run:{args.work_id}"
    elif args.command == "resume-allowance":
        audit_command = f"allowance-resume:{args.allowance_key}"
    elif args.command == "repair-allowance-latch":
        audit_command = f"allowance-latch-repair:{args.allowance_key}"
    elif args.command == "read-handoff-snapshot":
        audit_command = f"handoff-read:{args.snapshot_id}"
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
        elif args.command in (
            "create-plan", "amend-plan", "approve-requirement", "approve-plan",
            "reject-plan", "approve-run", "record-work-pass", "show-plan",
            "check-run-authorization",
        ):
            approvals = ApprovalService(store)
            if args.command == "create-plan":
                semantic = _load_payload_file(args.payload_file)
                outcome = approvals.create_plan(actor, args.command_id, semantic, now, reason=args.reason)
            elif args.command == "amend-plan":
                semantic = _load_payload_file(args.payload_file)
                outcome = approvals.amend_plan(actor, args.command_id, semantic, now, reason=args.reason)
            elif args.command == "approve-requirement":
                outcome = approvals.approve_requirement(actor, args.command_id, args.plan_id, now, reason=args.reason)
            elif args.command == "approve-plan":
                outcome = approvals.approve_plan(actor, args.command_id, args.plan_id, now, reason=args.reason)
            elif args.command == "reject-plan":
                outcome = approvals.reject_plan(actor, args.command_id, args.plan_id, now, reason=args.reason)
            elif args.command == "approve-run":
                outcome = approvals.approve_run(actor, args.command_id, args.plan_id, args.work_id, now, reason=args.reason)
            elif args.command == "record-work-pass":
                outcome = approvals.record_work_pass(actor, args.command_id, args.plan_id, args.work_id, now, reason=args.reason)
            elif args.command == "show-plan":
                outcome = approvals.get_plan(actor, args.plan_id, now)
            else:
                authorization = approvals.check_run_authorization(actor, args.plan_id, args.work_id, now)
                outcome = {**authorization, "ok": authorization["authorized"]}
        elif args.command in (
            "admit", "pause-product", "resume-product",
            "show-admission", "list-evaluations",
        ):
            if args.command == "show-admission":
                outcome = store.get_admission(actor, args.admission_id, now)
            elif args.command == "list-evaluations":
                outcome = {"evaluations": store.list_evaluations(actor, args.request_id, now)}
            elif args.command in ("pause-product", "resume-product"):
                operations = OperationsService(store)
                outcome = operations.pause(
                    actor, args.command_id, args.product,
                    args.command == "pause-product", now,
                    expected_head_sequence=args.expected_head_sequence,
                    reason=args.reason,
                )
            else:
                if not args.allocist_bin or not args.catalog_file:
                    return _emit(
                        {"ok": False, "code": "adapter_not_configured",
                         "detail": "allocist bin and catalog file are required"},
                        2,
                    )
                catalog = _load_payload_file(args.catalog_file)
                _validate_catalog(catalog)
                service = AdmissionService(
                    store, AllocistAdapter(args.allocist_bin), catalog,
                    max_snapshot_age_seconds=args.max_snapshot_age_seconds,
                )
                admit_payload = _load_payload_file(args.payload_file)
                outcome = service.admit(
                    actor, args.command_id, admit_payload, now, reason=args.reason
                )
        elif args.command == "resume-allowance":
            outcome = store.resume_allowance(
                actor, args.command_id, args.allowance_key, now, reason=args.reason
            )
        elif args.command == "repair-allowance-latch":
            repair_payload = {"allowance_key": args.allowance_key, "window_key": args.window_key}
            if getattr(args, "policy_revision_digest", None):
                repair_payload["policy_revision_digest"] = args.policy_revision_digest
            if getattr(args, "scope_id", None):
                repair_payload["scope_id"] = args.scope_id
            if getattr(args, "period_key", None):
                repair_payload["period_key"] = args.period_key
            outcome = store.repair_allowance_latch(
                actor, args.command_id,
                repair_payload,
                now, reason=args.reason,
            )
        elif args.command == "show-attempt":
            service = ExecutionService(store, None, ".", ".", ".")
            outcome = service.get_attempt(actor, args.attempt_id, now)
        elif args.command == "execute-attempt":
            if not (
                args.delegist_bin and args.target_root
                and args.adapter_executable and args.workspaces_root
            ):
                return _emit(
                    {"ok": False, "code": "adapter_not_configured",
                     "detail": "delegist bin, target root, adapter executable and workspaces root are required"},
                    2,
                )
            if getattr(args, "now", None) and not getattr(args, "synthetic", False):
                return _emit(
                    {"ok": False, "code": "invalid_payload",
                     "detail": "--now requires --synthetic (synthetic-only clock override)"},
                    2,
                )
            trusted_now_fn = _now  # live trusted clock
            synthetic_clock = bool(getattr(args, "synthetic", False)) and not getattr(args, "now", None)
            if getattr(args, "now", None):
                try:
                    from .store import parse_time

                    parsed_now = parse_time(args.now)
                except ValueError:
                    return _emit(
                        {"ok": False, "code": "invalid_payload",
                         "detail": "--now must be an ISO-8601 timestamp"},
                        2,
                    )
                trusted_now_fn = lambda parsed_now=parsed_now: parsed_now
            service = ExecutionService(
                store,
                DelegistAdapter(args.delegist_bin),
                args.target_root,
                args.adapter_executable,
                args.workspaces_root,
                max_snapshot_age_seconds=args.max_snapshot_age_seconds,
                trusted_now_fn=trusted_now_fn if not synthetic_clock else None,
                synthetic_clock=synthetic_clock,
            )
            outcome = service.execute(
                actor, args.command_id, _load_payload_file(args.payload_file), now,
                reason=args.reason,
            )
            if outcome.get("state") in ("held", "failed"):
                outcome = {**outcome, "ok": False}
        elif args.command in (
            "stop-attempt", "confirm-containment", "record-inspection",
            "inspect-attempt", "reconcile-attempt", "reconcile-billing",
        ):
            if args.command in ("inspect-attempt", "reconcile-attempt") and not (
                args.target_root and args.workspaces_root
            ):
                return _emit(
                    {"ok": False, "code": "adapter_not_configured",
                     "detail": "target root and workspaces root are required"},
                    2,
                )
            service = ExecutionService(
                store, None, args.target_root or ".", ".", args.workspaces_root or "."
            )
            if args.command == "stop-attempt":
                outcome = service.request_stop(actor, args.command_id, args.attempt_id, now, reason=args.reason)
            elif args.command == "confirm-containment":
                outcome = service.confirm_containment(
                    actor, args.command_id, args.attempt_id,
                    args.contained == "true", now, reason=args.reason,
                )
            elif args.command == "record-inspection":
                inspection = _load_payload_file(args.inspection_file)
                outcome = service.record_inspection(
                    actor, args.command_id, args.attempt_id, inspection, now,
                    reason=args.reason,
                )
            elif args.command == "inspect-attempt":
                outcome = service.inspect_attempt_draft(actor, args.attempt_id, now)
            elif args.command == "reconcile-billing":
                outcome = service.reconcile_billing_evidence(
                    actor, args.command_id, args.attempt_id, now,
                    settle_observed=bool(getattr(args, "settle_observed", False)),
                )
                if outcome.get("status") != "matched":
                    outcome = {**outcome, "ok": False}
            else:
                outcome = service.reconcile(
                    actor, args.command_id, args.attempt_id, args.disposition, now,
                    reason=args.reason,
                )
        elif args.command in (
            "verify-attempt", "show-verification", "accept-attempt",
            "sync-acceptance", "show-acceptance",
        ):
            if args.command == "show-verification":
                outcome = store.get_verification(actor, args.verification_id, now)
            elif args.command == "show-acceptance":
                found = store.get_acceptance_by_attempt(actor, args.attempt_id, now)
                outcome = found or {
                    "ok": False,
                    "code": "not_found",
                    "detail": f"no acceptance for attempt {args.attempt_id}",
                }
            else:
                adapter = None
                if args.contextist_bin and args.contextist_db and args.contextist_policy:
                    adapter = ContextistAdapter(
                        args.contextist_bin, args.contextist_db, args.contextist_policy
                    )
                if args.command == "verify-attempt":
                    if not (args.target_root and args.workspaces_root):
                        return _emit(
                            {"ok": False, "code": "adapter_not_configured",
                             "detail": "target root and workspaces root are required"},
                            2,
                        )
                    verifier = VerificationService(store, args.target_root, args.workspaces_root)
                    outcome = verifier.verify_attempt(
                        actor, args.command_id, args.attempt_id, now, reason=args.reason
                    )
                elif args.command == "accept-attempt":
                    service = AcceptanceService(store, adapter)
                    outcome = service.accept_and_sync(
                        actor, args.command_id, args.attempt_id, args.verification_id,
                        now, reason=args.reason,
                    )
                    if outcome.get("synced") is False:
                        outcome = {**outcome, "ok": False}
                else:
                    service = AcceptanceService(store, adapter)
                    outcome = service.sync_acceptance(actor, args.acceptance_id, now)
                    if outcome.get("synced") is False:
                        outcome = {**outcome, "ok": False}
        elif args.command == "issue-handoff-grant":
            from .handoff import HandoffService
            cmd_now = now
            if getattr(args, "now", None):
                try:
                    from .store import parse_time as _parse_time
                    cmd_now = _parse_time(args.now)
                except (TypeError, ValueError):
                    _emit({"ok": False, "error": {"code": "invalid_payload", "message": "invalid now timestamp"}})
                    return 2
            outcome = HandoffService(store).issue_grant(
                actor, args.command_id, _load_payload_file(args.payload_file), cmd_now,
                reason=args.reason,
                known_recipients={entry["principal_id"] for entry in mapping},
            )
        elif args.command in ("revoke-handoff-grant", "read-handoff-snapshot"):
            from .handoff import HandoffService
            cmd_now = now
            if getattr(args, "now", None):
                try:
                    from .store import parse_time as _parse_time
                    cmd_now = _parse_time(args.now)
                except (TypeError, ValueError):
                    _emit({"ok": False, "error": {"code": "invalid_payload", "message": "invalid now timestamp"}})
                    return 2
            handoff = HandoffService(store)
            if args.command == "revoke-handoff-grant":
                outcome = handoff.revoke_grant(
                    actor, args.command_id,
                    {"grant_row_id": args.grant_row_id}, cmd_now, args.reason,
                )
            else:
                outcome = handoff.read_granted(
                    actor, args.snapshot_id, cmd_now,
                    offset=args.offset, limit=args.limit,
                )
        elif args.command == "record-reconciliation-evidence":
            outcome = store.record_reconciliation_evidence(
                actor, args.command_id, _load_payload_file(args.payload_file), now,
                reason=args.reason,
            )
        elif args.command in ("record-observation", "list-observations", "summarize"):
            measurements = MeasurementService(store)
            if args.command == "record-observation":
                outcome = measurements.record_observation(
                    actor, args.command_id, _load_payload_file(args.payload_file), now,
                    reason=args.reason,
                )
            elif args.command == "list-observations":
                outcome = {"observations": store.list_observations(actor, args.request_id, now)}
            else:
                outcome = measurements.summarize(
                    actor, args.product, args.window_start, args.window_end, now,
                    staffed_hours=args.staffed_hours,
                )
        elif args.command in ("dashboard", "drill-down", "trace-attempt", "conversation-view"):
            operations = OperationsService(store)
            if args.command == "dashboard":
                outcome = operations.dashboard(
                    actor, args.product, args.window_start, args.window_end, now,
                    staffed_hours=args.staffed_hours, outcome=args.outcome,
                )
            elif args.command == "drill-down":
                outcome = operations.drill_down(
                    actor, args.metric, args.product,
                    args.window_start, args.window_end, now, outcome=args.outcome,
                )
            elif args.command == "trace-attempt":
                outcome = operations.trace_attempt(actor, args.attempt_id, now)
            else:
                outcome = operations.conversation_view(actor, args.request_id, now)
        elif args.command == "post-message":
            conversation = ConversationService(store, None)
            message_payload = {
                "request_id": args.request_id,
                "product_id": args.product,
                "body": args.body,
            }
            if args.proposal_id:
                message_payload["proposal_id"] = args.proposal_id
            outcome = conversation.post_message(actor, args.command_id, message_payload, now)
        elif args.command == "show-proposal":
            outcome = store.get_proposal(actor, args.proposal_id, now)
        else:
            adapter_trio = [
                args.contextist_bin,
                args.contextist_db,
                args.contextist_policy,
            ]
            if any(adapter_trio) and not all(adapter_trio):
                return _emit(
                    {"ok": False, "code": "adapter_not_configured",
                     "detail": "contextist bin/db/policy must be set together"},
                    2,
                )
            configured = all(adapter_trio) and bool(args.sources_root)
            if args.command == "initialize-context" and not configured:
                return _emit(
                    {"ok": False, "code": "adapter_not_configured",
                     "detail": "contextist bin/db/policy and sources root are required"},
                    2,
                )
            if args.command in ("analyze", "converse") and not args.sources_root:
                return _emit(
                    {"ok": False, "code": "adapter_not_configured",
                     "detail": "sources root is required for analyze/converse"},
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
            elif args.command == "retrieve-context":
                outcome = service.retrieve_context(actor, args.request_id, now)
            elif args.command == "analyze":
                conversation = ConversationService(store, service)
                outcome = conversation.analyze(
                    actor,
                    args.command_id,
                    {
                        "request_id": args.request_id,
                        "question": args.question,
                        "participant": args.participant,
                    },
                    now,
                )
                outcome = {**outcome, "proposal": store.get_proposal(actor, outcome["proposal_id"], now)["proposal"]}
            else:  # converse
                conversation = ConversationService(store, service)
                session = uuid.uuid4().hex[:8]
                turns = 0
                failed_turns = 0
                for raw_line in sys.stdin:
                    text = raw_line.strip()
                    if text == "exit":
                        break
                    if not text:
                        continue
                    turns += 1
                    turn_id = f"conv-{session}-{args.request_id}-{turns}"
                    turn_now = _now()
                    try:
                        if text.startswith("ask "):
                            recorded = conversation.analyze(
                                actor,
                                turn_id,
                                {
                                    "request_id": args.request_id,
                                    "question": text[4:],
                                    "participant": args.participant,
                                },
                                turn_now,
                            )
                            proposal = store.get_proposal(actor, recorded["proposal_id"], turn_now)
                            print(
                                json.dumps(
                                    {
                                        "ok": True,
                                        "proposal_id": proposal["proposal_id"],
                                        "proposal": proposal["proposal"],
                                    },
                                    sort_keys=True,
                                )
                            )
                        else:
                            posted = conversation.post_message(
                                actor,
                                turn_id,
                                {
                                    "request_id": args.request_id,
                                    "product_id": args.product,
                                    "body": text,
                                },
                                turn_now,
                            )
                            print(json.dumps({"ok": True, **posted}, sort_keys=True))
                    except (StoreError, ContextistAdapterError) as exc:
                        failed_turns += 1
                        code = getattr(exc, "code", "error")
                        print(
                            json.dumps(
                                {"ok": False, "code": code, "detail": getattr(exc, "detail", str(exc))},
                                sort_keys=True,
                            )
                        )
                outcome = {
                    "request_id": args.request_id,
                    "turns": turns,
                    "failed_turns": failed_turns,
                    "ok": failed_turns == 0,
                }
    except ContextistAdapterError as exc:
        return _emit({"ok": False, "code": exc.code, "detail": exc.detail}, 2)
    except StoreError as exc:
        return _emit({"ok": False, "code": exc.code, "detail": exc.detail, **exc.fields}, 2)
    except sqlite3.Error as exc:
        return _emit({"ok": False, "code": "store_error", "detail": str(exc)}, 1)
    finally:
        store.close()
    return _emit({"ok": True, **outcome}, 0 if outcome.get("ok", True) else 2)


if __name__ == "__main__":
    sys.exit(main())
