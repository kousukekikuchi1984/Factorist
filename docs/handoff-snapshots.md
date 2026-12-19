# Immutable scoped handoff snapshots (P12-S)

Basis: managing revision `917137f48ab4f39df92d97bf2ecd5566ca02917e`
(P12-R merged). A handoff snapshot is a private, unpublished,
content-addressed record of one authorized work item's pinned
evidence. Generation alone grants no reader access: snapshots
are internal product-scoped records (readable only by product
members holding `read_request` through internal APIs), and
disclosure to a replacement principal requires the separate
owner approval (P12-T) and read grant (P12-U) steps, exposed
through the offline MCP adapter (P12-V).

## Construction (`factorist.handoff.HandoffService`)

`build_snapshot(actor, {request_id, work_id}, now, contextist_bundle=None)`
resolves the **current** plan revision for the request (older
revisions' attempts are not carried into a current-revision
snapshot) and collects only allowlisted summaries:

- work identity (ids, title, dependencies) and plan digests
  (requirements/criteria/target/budget/plan — texts are not
  stored in the product, only their digests);
- objectives/constraints/open questions from a ready
  Contextist bundle when supplied (bound to this
  request/product/work, with revision/generation not older
  than the stored link head, else the build fails closed);
- approved decisions (grant kind/subject digest/approver);
- execution summaries (state, selector, receipt status,
  identity evidence, hold reasons, tree/patch digests, paths);
- verification summaries (result, tree digest, oracle version,
  check ids+statuses only);
- acceptance summaries (ids, verification id, tree digest, acceptor);
- observation summaries (id, role, evidence source label,
  interval — never metrics payloads);
- registered source references (id, revision, digest, scope,
  authority class — never locators or file content);
- the Contextist checkpoint (link head revision/generation)
  and latest artifact status.

Excluded by construction: chat/messages, proposals' bodies,
prompts, raw logs, metrics payloads, credentials, unrelated
work, and file contents. Unresolved work/plan/context-link
references and blocked or stale bundles fail closed
(`snapshot_unresolved`); another product's work is invisible
to actors outside its product scope.

## Identity and immutability

The snapshot id is `snap-<first 16 hex of digest>` where the
digest is SHA-256 over canonical JSON (`sort_keys`, compact
separators, UTF-8, `ensure_ascii=False`): identical
input reproduces the identical snapshot (idempotent replay),
any content change produces a distinct digest, and stored
snapshots are immutable (update/delete triggers) so later
upstream changes never rewrite history. Full revision ids
(64-hex Delegist pins, plan revisions, source revisions,
Contextist head) are preserved verbatim.

Schema v16 adds the `handoff_snapshots` table and v17 the
`handoff_approvals` table (both additive migrations);
pre-existing rows and held attempts are untouched.

## Read grants (P12-U, schema v18)

`issue_handoff_grant` creates a scoped, expiring read grant
only under a current approved decision for the exact
digest/recipient; `revoke_handoff_grant` ends it explicitly.
Every granted read revalidates, in order: the reader's own
grant status, recipient/digest binding, revocation, the
configured expiry instant (exact expiry denies), and parent
authority (the grant's approval must still be the latest
decision). Evaluation completion is a separate owner decision
(`evaluation_complete`) for the named reader and exact
snapshot; it ends access independently of artifact acceptance
and implementation grant expiry. There is no automatic
renewal: regranting after expiry/revocation requires a newer
owner decision than the one the dead grant was issued under.
A synthetic 24-hour maximum lifetime is enforced at issuance
(overlong grants are rejected); reads deny at exact expiry.
Grant rows are append-only except the single transition to
revoked (database triggers enforce this); the CLI boundary
requires the recipient to be a mapped principal and a
parseable future expiry. Allowed reads append a
minimal-metadata fact (snapshot +
recipient digest only, never content); denials are audit-only
and indistinguishable (missing, foreign, and ungranted
snapshots all read as access denied). Retention of the
snapshot row is independent of reader access. Transport and
identity binding for external readers belong to P12-V.

## Local MCP adapter (P12-V)

`factorist.handoff_mcp` exposes one tool, `read_handoff_snapshot`,
over in-process calls or local stdio (line-delimited JSON-RPC
2.0; `python -m factorist.handoff_mcp --db … --mapping …
--external-id …`). There is no network listener, app
registration, credential issuance, or tunnel. Caller identity
comes only from the trusted provider configured outside the
protocol (in-process callable or the protected mapping file,
re-read per call); role/scope/principal arguments in a request
are rejected, and there is no anonymous fallback. Each call
re-resolves identity and reauthorizes the read grant, so
expiry, revocation, supersession, and completion deny
immediately. Responses carry only the granted content, scoped
citations to the same snapshot, and paging metadata; the
digest covers the full snapshot content while `execution` is
paged, so clients must not re-hash a single page. A future
remote transport would additionally need authenticated,
per-caller identity binding (for example OAuth) before any
network exposure; that requirement is documented here and
deliberately not implemented.

## Owner approval (P12-T, schema v17)

Disclosure decisions are recorded in `handoff_approvals`
(v17, additive) by `HandoffService.preview_snapshot` /
`decide_snapshot`, backed by `store.decide_handoff_snapshot`:

- Authority is the `approve_handoff` operation resolved from
  the protected principal mapping — owner-only preview and
  explicit approve/reject commands. Payload text never
  establishes the approver.
- Every decision binds approver, work, recipient, snapshot
  digest, and an expected version (the current decision count
  for that snapshot). Stale previews lose deterministically
  (`stale_version`), including under concurrent commands.
- Approval is never inherited across regeneration, edits, or
  recipient changes: a new digest is a new snapshot with its
  own decision chain. Participants in the underlying work
  (snapshot creator, plan creator, launchers, verifiers,
  acceptors) and the recipient themselves may not approve
  (`self_approval`). Every decision records an auditable
  reason and timestamp; identical command replays return the
  original decision, changed payloads under one command id are
  rejected.
- Approval alone grants no access, authorizes no execution,
  accepts no artifact, and publishes nothing: read grants are
  the separate P12-U step.
