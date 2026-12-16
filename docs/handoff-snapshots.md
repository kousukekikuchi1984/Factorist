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

Schema v16 adds only the `handoff_snapshots` table (additive
migration); pre-existing rows and held attempts are untouched.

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
