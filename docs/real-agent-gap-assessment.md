# Real-agent integration gap assessment (offline)

## Current scope at LR02

The [pinned client inventory](p12-lr-capabilities.md) updates the
[LR01 baseline](readiness-assessment.md#lr01-offline-baseline). Neither
role has a verified inference path. On a controlled route the host holds
the opaque Delegist adapter before invocation with `fanout_unenforceable`.
The [mediation audit](mediation-audit.md) covers synthetic delivery and
accounting. The [LR plan](p12-live-readiness.md) keeps live use blocked.
The P11 launch descriptions below apply to the historical rehearsal.

## Historical P12-A assessment

Managing revision: `13648c798d5a93905193dcd80262c5e93b01ee04`
(P12-A merged) on top of P11 rehearsal
`f482d3f24190e8bd92c1837f3118985a3ca8c727`. This
document traces how a real reasoning participant and coding agent
*could* replace the P11 doubles. It wires nothing live: **no route
below is selected, no provider is contacted, and selecting a route
remains an owner decision recorded outside Git.**
`live_agent_feasibility` and `economic_benefit` stay `untested`.

## What the rehearsal actually used

| Layer | P11 double | Real component involved | Evidence |
| --- | --- | --- | --- |
| Reasoning | `ScriptedParticipant` in-process (`src/factorist/conversation.py`) | none (deterministic rules over the evidence bundle) | `tests/test_product_conversation.py`, P11 runner |
| Coding agent | Mock ACP peer (`codex-acp` script written by the test runner) | Real Delegist binary drives it over ACP | `tests/run_product_p06.py`, `tests/run_product_p11.py` |
| Patch content | Synthetic patch produced by the cooperating mock peer on the disposable copy | Delegist adapter dispatch/containment; Factorist classifies the resulting tree (digest, unauthorized paths, hold reasons) | `tests/run_product_p06.py`, P11 runner |
| Routing | — | Real Allocist binary, fixed fixture snapshot | `tests/run_product_p05.py` |
| Context/knowledge | — | Real Contextist binary, disposable DB | `tests/run_product_p02.py`, P11 sync |
| Verification | Protected oracle in-process subprocesses | Real validator/tests from the target tree | `tests/run_product_p08.py` |
| Humans | Scripted principals (`os:paula`, `os:rhea`, `os:rachel`) | none | usability remains **untested** |

### CLI composition root (`src/factorist/cli.py`)

The CLI is where a replacement participant or agent would actually
be wired, so it is part of the trace:

- `analyze`/`converse` accept `--participant` as a free string
  (default `scripted`) and build `ConversationService` with its
  default registry — only `scripted` is registered there. Any other
  name is rejected at analysis time (`unknown reasoning
  participant …`, `conversation.py`). Reproducer: `analyze
  --participant foo` over a seeded store fails with that rejection;
  there is no CLI flag to register an external participant today.
- The acting principal is resolved in the CLI from the mapping file
  (`resolve_principal(mapping, args.external_id)`); unknown external
  IDs are audited and refused.
- `execute-attempt` wires the concrete Delegist binary, target
  root, adapter executable, and workspaces root into
  `ExecutionService` per invocation; without all four it returns
  `adapter_not_configured` and launches nothing. A real adapter
  would enter through exactly this wiring. (The test runners pass
  the mock peer through the same `adapter_executable_path`
  parameter, but construct `ExecutionService` directly rather than
  via this CLI entry point.)

## Handoff map

| Handoff | Data crossing | Identity boundary | Process boundary | Filesystem boundary | Network boundary | Enforced by |
| --- | --- | --- | --- | --- | --- | --- |
| Authorized evidence → proposal | Retrieval bundle (citations, excerpts, omissions) | PM principal resolved from mapping; product scope checked | In-process call | Sources root read by host; excerpts only for authorized actors | none (local) | Factorist (`ContextService.retrieve_context`, `ConversationService.analyze`) |
| Proposal → admission | Plan/work IDs, run authorization | Approver/operator grants rechecked | In-process | Store DB local | none | Factorist store (`run_authorization`) |
| Admission → execution | Binding (launcher, selector, account), dispatch intent | Operator grant at admission and again at execute | Delegist subprocess, operator OS user | Isolated worker copy; fresh HOME; adapter binary copied into `bin/` | **not denied** (host network inherited) | Delegist (adapter dispatch; cleanup beyond the direct child is Delegist's own — see Coding agent seam) + Factorist (intent/record, timeout) |
| Execution → verification | Frozen worker tree under `workspaces/` | Verifier principal ≠ launcher (self-review refused) | Oracle subprocesses, minimal env (`PATH` only) | Sandbox copies; store/oracle sources remain readable by the same OS user | **not denied** | Factorist oracle (convention, not OS isolation) |
| Verification → acceptance | Verdict, artifact digest, evidence references | Verifier principal ≠ launcher (self-review refused); acceptor grant checked | In-process service calls | Frozen worker tree copies | none (local) | Factorist oracle + acceptance service |
| Acceptance → knowledge | Evidence reference, observation, checkpoint | Acceptor grant; mapping-resolved actor | Contextist subprocess per call | Contextist DB local; policy file host-side | none (local binary) | Factorist adapter + Contextist policy file |
| Replacement actor | Store records only (no chat) | New principal resolved from mapping | In-process reads | Same store files | none | Factorist scoped reads |

## Seam-by-seam gaps

### Reasoning participant seam

`ConversationService.analyze` calls `participant.analyze(bundle)`
in-process from the default registry, which contains only
`scripted` (`register_participant` exists and tests use it to add
recording fakes, but the CLI never registers anything beyond the
default). A real participant needs, at minimum:

1. **Transport**: an out-of-process adapter (process or approved
   endpoint) speaking a versioned request/response schema equal to
   today's bundle/proposal dicts. Owner: Factorist host. Smallest
   reproducer: register a recording fake participant (done in
   `tests/test_product_conversation.py`) — it proves the seam
   exists in-process and shows the exact bundle shape a transport
   must carry.
2. **Pre-send gate**: runtime.md requires data/destination/budget
   checks *before* even the initial request, with a separate
   preauthorized analysis allowance. None exists today — the bundle
   (with excerpts) would leave the host unchecked. Owner: Factorist
   host policy. Reproducer: `analyze` with `include_full_text`
   citations shows excerpts are assembled with no egress check.
3. **Response discipline already present**: structural validation,
   fabricated-citation rejection, and forbidden-key rejection
   (`validate_proposal`) carry over unchanged to any transport.

Compatible isolated offline participant: the scripted participant
*is* the compatible offline stand-in (deterministic, no egress).
Separately authorized external runtime: **unresolved route** — no
endpoint, model, account, or data class is selected.

### Coding agent seam

`ExecutionService` resolves the exact launcher/selector from
admission and invokes the real Delegist binary once, with a
host-installed adapter executable copied into the attempt `bin/`.
Replacing the mock peer with a real coding agent needs, at minimum:

1. **Adapter provisioning**: a pinned real adapter binary
   (checksum-verified, operator-installed) instead of the test
   mock. Owner: operator/deployment. Reproducer: point
   `--adapter-executable` at the mock and count launches via its
   log (P06/P08 runners) — the seam is exercised, the payload is not.
2. **Process isolation**: today everything runs as the operator's
   OS user; there is no execution identity, CPU/storage bound, and
   no egress denial. The timeout is Factorist's (passed to the
   adapter's `run_once`), and timing out kills only the direct
   child — in the P11 stall scenario the stalled mock peer survived
   Delegist's termination and the runner had to kill it manually
   (`tests/run_product_p11.py`, interrupted-attempt scenario), so
   containment of grandchildren depends on Delegist's own cleanup.
   Runtime requires a separate execution identity, bounded
   resources, and denied outbound access by default. Owner:
   deployment/host. Reproducer: `ExecutionService` env is
   `{HOME, PATH}` only — inspect `src/factorist/execution.py` launch
   construction; plus the P11 stall scenario above.
3. **Effective-model enforcement**: admission binds the exact
   selector and Delegist sends `--model` (`execution.py` argv
   construction); Factorist detects substitution only *after* the
   run, by inspecting the report's `model_selection`/`worker_usage`
   fields. That is post-hoc detection, not prevention: the runbook
   excludes observation-only routes from sensitive work and
   requires the route itself to enforce the exact model/account.
   Owner: route selection (the evidence rules for what would
   justify admitting a route are defined offline in
   [evidence rules](evidence-rules.md)). Unresolved until a route
   proves enforcement.
   Reproducer: `tests/test_product_execution.py`
   (`test_model_substitution_held`) drives a fake Delegist report
   naming a different model — the attempt is held only after the
   run completes; end-to-end, `tests/integration_host.py`
   (`substitute_to`, exercised in `tests/run_integration_blocked.py`)
   blocks publication after a completed run.

Compatible isolated offline participant: mock ACP peer (current).
Separately authorized external runtime: **unresolved route**.

### Identity seam

Principals resolve from an operator mapping file by external ID
(CLI defaults to the OS user as a stand-in for a protected
session). There is no real session authentication, no OS-user
separation between host/verifier/worker, and the mapping file gets
no permission restriction in the runners (the only `0600` in P11 is
on the Contextist policy file, not the principal mapping); a
deployment must protect it explicitly. Minimum missing:
deployment-provided authenticated identity per role. Owner:
deployment. Reproducer: `resolve_principal` in
`src/factorist/store.py` accepts any mapped external ID string.

### Filesystem seam

Worker isolation is copy-based: the target is copied wholesale
(including `.git`), snapshots exclude `.git` contents except a
HEAD/config/hooks summary, and the verifier copies the tree again.
The store, oracle code, and target all sit on the same filesystem
under one OS user, so a hostile worker could read them; nothing
OS-enforces the boundary. Minimum missing: an execution identity
with filesystem permissions limited to the worker copy. Owner:
deployment/host. Reproducer: worker tree and store DB share the
runner's temp root permissions in P11.

### Network seam

No component is network-denied: Allocist/Contextist/Delegist
subprocesses inherit the host network (they are local binaries
driven over stdio, and the mock peer never dials out). A real
adapter *would* gain egress by default. Minimum missing: egress
policy for the worker/verifier processes. Owner: deployment.
Reproducer: environment construction is minimal in both places —
`{"PATH": ...}` only in `src/factorist/oracle.py`, `{"HOME", "PATH"}`
in `src/factorist/execution.py` — but network access is untouched
in both.

## Offline validation procedure

Anyone with the usual offline toolchain (git, Python, cargo, and
network access only to fetch/build the pinned component CLIs — no provider)
can re-derive this assessment:

1. `python3 tests/run_product_p11.py` — full rehearsal (scripted
   reasoning, mock ACP, real CLIs); gate report shows
   `live_agent_feasibility: untested`.
2. `python3 -m unittest tests.test_product_conversation tests.test_product_execution tests.test_product_verification`
   — seam-level behavior (validation, classification, oracle).
3. Inspect seams directly: `grep -n "participants" src/factorist/conversation.py`,
   `grep -n "run_once\|copytree\|env=" src/factorist/execution.py`,
   `grep -n "subprocess" src/factorist/*.py`.
4. Confirm no live path exists: `grep -rn "https://\|http://" src/factorist/`
   returns no matches — the product runtime contains no HTTP client
   or endpoint literal. (Any future transport must be added behind
   the pre-send gate above, not wired ad hoc.)

## What a mock cannot prove

- That any real reasoning model follows the proposal schema,
  respects citations, or stays within a budget (transport and
  pre-send gate do not exist yet).
- That any real coding agent honors path limits, selector binding,
  or prompt bounds under Delegist containment (mock peer is
  cooperative by construction).
- Effective model/account identity, billing, quota, or latency
  under real providers (the offline [evidence rules](evidence-rules.md)
  define what would justify admission and reconciliation; proving
  them against a real route remains a live step).
- Human usability of the conversation/operations views (P11 used
  scripted actors; a PM and independent reviewer must still walk
  the trial path unaided).
- Economic benefit of any kind.
