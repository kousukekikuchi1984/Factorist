# Proposed runtime and records

[Review guide](README.md) · [Trial](trial.md) · [Implementation tasks](tasks.md)

## One process, two views

Start a local application on demand. A terminal conversation and a tabular operations view use the same authorized commands and queries. A user can switch views by request ID. No resident coordinator is required. The application can exit with pending work recorded. An existing orchestrator can drive the same commands with its own grant.

```mermaid
flowchart LR
  H[Human] --> UI[Conversation or operations]
  R[Replaceable reasoning or planning agent] -->|proposals| API
  UI --> API[Factorist command and query boundary]
  subgraph Host[Trusted local installation]
    API --> K[Source resolver]
    API --> T[Policy and state transitions]
    T --> DB[(Product records and pending operations)]
    DB --> API
    T --> A[Allocist]
    T --> X[Execution adapter]
    T --> V[Independent verification adapter]
  end
  K --> S[Approved sources]
  K --> C[Contextist work store]
  T -->|checkpoint and evidence| C
  X --> D[Delegist]
  D --> W[Isolated worker]
  W -->|candidate bytes| E[Protected artifact intake]
  E --> V
  V -->|verdict and digest| T
```

The trusted host invokes pinned local CLIs. Resolve identity from a protected session or operating-system principal mapped by an operator. Never take roles or identity from prompt text. Use a separate execution identity, fresh workspace and HOME, read-only base, explicitly writable target paths, bounded CPU/time/storage and denied outbound access by default. Protect the application store, test oracle and executable paths from worker access. Run untrusted candidate code in a separate disposable verifier sandbox with no secrets. The verifier controller captures results outside it.

The reasoning adapter receives an authorized question and versioned evidence bundle. It returns proposed claims and source IDs through a constrained response, with no direct shell or database grant. For a real reasoning call, apply data, destination and budget checks before sending even the initial request. Use a preauthorized analysis allowance separate from the implementation grant. Record its consumption and stop on exhaustion. An existing authorized client can supply this response manually for the first trial. Switching clients must leave work IDs, decisions and access controls intact.

## Commands and consistency

A command carries a unique command ID, target and expected version, operation, parameters and correlation ID. Bind the authenticated principal and payload digest on receipt. Recheck authorization on replay. Return the original outcome for an identical authorized replay, reject changed content, and return a conflict with the current version on stale writes. A stale UI must show a diff before resubmission. Agent tools use this same boundary.

Use one Factorist-owned local transactional store (SQLite proposed) separate from Contextist. In one transaction update current rows, append a fact with sequence, timestamp, actor, reason, before/after versions and causal link, and queue any external write. Store denied actions in a protected audit trail without sensitive payloads. Current rows serve both views at a common sequence. Keep immutable history for audit without requiring event replay to start the application. Show the last sequence, Contextist revision and pending sync on both views.

| Record and correlation | Authority and lifetime |
| --- | --- |
| Actor ID, kind, issuer, grants, delegator, expiry, revocation | Operator controls credentials. Factorist retains historical actor and grant IDs with each decision. Never recycle identities. |
| Product → request → requirement revision → proposal → decision | Factorist stores alternatives, uncertainty, cited source versions, rationale, actor and approved or rejected scope. New revisions point to predecessors. |
| Plan revision → dependent work items → logical operation → attempts | Factorist stores base commit, acceptance criteria digest, approved paths, policy version, budget, assignment, reservation, dispatch intent, timestamps and interventions. A plan can cover several items. Detect cycles and require accepted predecessors. |
| Attempt → snapshot, recommendation, admission, receipt, usage and recovery actions | Factorist retains the input and output identities, resource and profile references, process handle, observed exit, errors, quarantine and reconciliation decisions. Provider and runtime records remain authoritative for billing and process state. |
| Artifact digest → verification runs → acceptance → release decision | Protected immutable bytes and verifier output remain outside the database. Record locator, digest algorithm, owner, verifier revision, criteria, result, reviewer and validity. A release requires a separate grant and is disabled here. |
| Contextist work ID + store identity + revision/generation | Contextist owns committed work context. Factorist maps its IDs to these receipts and records which facts have synced. A checkpoint cannot authorize a launch. |

## Knowledge across scopes

Resolve an explicit scope chain on each analysis and before approval. A project can reference several systems. Store those links explicitly. Scope labels do not grant access.

| Scope | Example source or record |
| --- | --- |
| Organization | Operator-approved security, data handling, delegation and budget rules |
| Product | Owner’s vision, objectives, glossary, accepted and rejected product choices |
| System | Versioned architecture decisions, invariants, API and data contracts |
| Project | Target repository and base, functional requirements, performance and operational limits |
| Work | Approved requirement, plan, acceptance criteria, open questions and Contextist checkpoint |
| Execution | Exact attempt, route, runtime and telemetry observations |
| Evidence | Immutable source excerpt locator, artifact, test result or operator attestation |

Register a source with scope, custodian, locator, immutable revision, selector, digest, authority class, audience, effective interval and supersession link. Record claim type (normative rule, observation, inference or hypothesis) separately from disposition (proposed, approved, rejected, superseded). A test can demonstrate behavior without defining policy. A discussion becomes a decision only through an authorized command.

Resolve applicable mandatory policies first, then current specifications, decisions, work context and optional observations. Intersect restrictions. Never silently override a broader prohibition. Block on inaccessible mandatory evidence, conflicting authorities, stale approvals or missing required context. Report omissions without disclosing restricted content. Pin what was consulted, including unresolved questions. Treat retrieved content as untrusted input, never as tool authorization. Reasoning agents return claims, citations, confidence limits, feasibility, design impacts, security/operations risks and alternatives. A person resolves ambiguous conflicts.

After acceptance append a product-scoped decision and artifact observation linked to its base, then sync work references. In later conversations show “accepted, not released” beside the still-current repository rule. Advance a normative source pointer only on an authorized publication of a verified new revision. Preserve superseded facts for as-of queries. Application decisions are authoritative for factory actions. Contextist stores their references, avoiding competing approval histories.

## Decision rights

Roles describe capabilities, not an organization chart. Deny by default. Each grant names principal, product, operations, data class, paths, spend, expiry and delegator. Check grants on reads, writes, admission and resume. No agent may widen a grant.

| Actor | Permitted with an explicit grant |
| --- | --- |
| PM / product owner | Initiate, discuss, amend or reject requests, approve requirement versions and accept business outcomes |
| Architect | Assess cross-system impact and approve invariant or specification revisions within scope |
| Engineer | Plan, define tests, inspect artifacts, request rework and investigate interruptions |
| Engineering manager / operator | Set budget and runtime limits, authorize attempts, pause, revoke and resolve uncertain external effects |
| Reasoning agent | Retrieve permitted evidence, compare alternatives and propose changes |
| Orchestration agent | Propose dependencies, request transitions and coordinate already approved work |
| Coding agent | Modify only the isolated target within one admitted attempt |
| Verification agent | Inspect frozen artifacts, provide evidence and recommendations under a separate identity. Protected tests determine the technical verdict. |

Three modes share one policy check. **Advisory** allows reads and proposals only. **Supervised** requires separate human decisions for requirements, changed specs, plan, run and acceptance. **Bounded delegation** can later authorize named agents to decide or execute specific low-risk actions under time and cost ceilings. The owner retains control of policy and exceptions. Never allow a worker to verify or accept its own artifact. The trial uses supervised mode.

## Lifecycle and crash boundaries

```mermaid
sequenceDiagram
  actor PM
  participant F as Factorist
  participant C as Contextist
  participant A as Allocist
  participant D as Delegist
  participant V as Independent verifier
  PM->>F: Request change
  F->>C: Read pinned context
  F-->>PM: Cited conflict and alternative
  PM->>F: Approve requirement revision
  F->>F: Check plan approval, run grant and prerequisites
  F->>A: Frozen snapshot
  A-->>F: Recommendation
  alt Selected and admissible
    F->>F: Commit reservation and dispatch intent
    F->>D: Invoke once
    alt Consistent completed receipt
      D-->>F: Receipt and private report reference
      F->>V: Frozen bytes and criteria
      V-->>F: Independent verdict
      F-->>PM: Request acceptance if all gates pass
      PM->>F: Accept bound digest
    else Missing or conflicting outcome
      F->>F: Hold attempt for reconciliation
    end
  else Blocked
    F-->>PM: Reasons and next permitted action
  end
  F->>C: Publish evidence reference and checkpoint
```

- **Request:** draft → analysis → proposed → approved or rejected. Version plan and criteria independently. Bind approvals to exact inputs. Material edits or source drift invalidate dependent approvals, hold affected work and require review. Never silently retarget an in-flight attempt.
- **Work:** waiting → ready → admitted → dispatched → verifying → awaiting acceptance → accepted or rework. Pause prevents new dispatches. An authorized stop requests containment and records whether it succeeded. Resume revalidates all gates. Cancellation never implies rollback. Persist the original logical operation across handoffs. Allocate a new attempt only after explicit disposition of its predecessor.
- **Admission:** recheck current policy, grants, approved base, cap, capacity, expiry and catalog mapping. Resolve the exact selector and enforce provider/account through the runtime. Atomically claim a unique unresolved logical operation and the one available slot. Concurrent pause or revocation must serialize with authorization. Deferred waits for fresh facts, rejected needs review, invalid input stops. No silent fallback.
- **Dispatch:** record intent before crossing the process boundary. Recheck stop flags immediately before launch. A crash on either side can be ambiguous. No automatic retry. Classify receipt plus dispatcher exit as completed/0, failed/1 or unknown/2. Missing or contradictory evidence is unknown. Inspect descendants, workspace including untracked changes, reports and external effects. Quarantine residuals even on failure. Hold the slot until termination and effects are reconciled. A timeout alone never frees it.
- **Disposition:** preserve execution status, policy compliance, verification, acceptance and release independently. Require consistent completion, affirmative required policy evidence, intact digest, passing protected checks and authorized review for acceptance. Inconclusive results block advancement. Reverify the same bytes without dispatch. Reconciled never-started attempts require fresh permission before retry. Escalate ambiguous outcomes to the operator.
- **Sync:** retry only idempotent Contextist writes with identical principal, command ID and content. Reread on stale revision/generation. Keep a failed write pending across restarts. Block dependent actions until mandatory context is current. No distributed transaction or automatic replay of external execution.

## Operations and retention

Keep raw transcripts optional and short-lived. Never index secrets, private previews or prompts in telemetry. Restrict evidence access at query time and before export. Agree on data region, encryption, backup owner and retention periods by class before use. Retain decisions and minimal trace links under the approved schedule. Purge expired bodies, record tombstones and mark any unverifiable claim. Store data outside Git. Restore a consistent database and artifact snapshot in isolation, verify digests and compare active attempts with runtime records before reopening admission. If the store is unavailable, stop new dispatches.
