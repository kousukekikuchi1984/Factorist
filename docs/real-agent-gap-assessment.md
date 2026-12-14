# Real-agent integration gap assessment (offline)

Assessment date basis: managing revision
`13648c798d5a93905193dcd80262c5e93b01ee04` (P12-A merged) on top of
P11 rehearsal `f482d3f24190e8bd92c1837f3118985a3ca8c727`. This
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
| Routing | — | Real Allocist binary, fixed fixture snapshot | `tests/run_product_p05.py` |
| Context/knowledge | — | Real Contextist binary, disposable DB | `tests/run_product_p02.py`, P11 sync |
| Verification | Protected oracle in-process subprocesses | Real validator/tests from the target tree | `tests/run_product_p08.py` |
| Humans | Scripted principals (`os:paula`, `os:rhea`, `os:rachel`) | none | usability remains **untested** |

## Handoff map

| Handoff | Data crossing | Identity boundary | Process boundary | Filesystem boundary | Network boundary | Enforced by |
| --- | --- | --- | --- | --- | --- | --- |
| Authorized evidence → proposal | Retrieval bundle (citations, excerpts, omissions) | PM principal resolved from mapping; product scope checked | In-process call | Sources root read by host; excerpts only for authorized actors | none (local) | Factorist (`ContextService.retrieve_context`, `ConversationService.analyze`) |
| Proposal → admission | Plan/work IDs, run authorization | Approver/operator grants rechecked | In-process | Store DB local | none | Factorist store (`run_authorization`) |
| Admission → execution | Binding (launcher, selector, account), dispatch intent | Operator grant at admission and again at execute | Delegist subprocess, operator OS user | Isolated worker copy; fresh HOME; adapter binary copied into `bin/` | **not denied** (host network inherited) | Delegist (containment) + Factorist (intent/record) |
| Execution → verification | Frozen worker tree under `workspaces/` | Verifier principal ≠ launcher (self-review refused) | Oracle subprocesses, minimal env (`PATH` only) | Sandbox copies; store/oracle sources remain readable by the same OS user | **not denied** | Factorist oracle (convention, not OS isolation) |
| Acceptance → knowledge | Evidence reference, observation, checkpoint | Acceptor grant; mapping-resolved actor | Contextist subprocess per call | Contextist DB local; policy file host-side | none (local binary) | Factorist adapter + Contextist policy file |
| Replacement actor | Store records only (no chat) | New principal resolved from mapping | In-process reads | Same store files | none | Factorist scoped reads |

## Seam-by-seam gaps

### Reasoning participant seam

`ConversationService.analyze` calls `participant.analyze(bundle)`
in-process from a registry that contains only `scripted`. A real
participant needs, at minimum:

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
   OS user; there is no execution identity, CPU/time/storage bound
   beyond Delegist's own timeout, and no egress denial. Runtime
   requires a separate execution identity, bounded resources, and
   denied outbound access by default. Owner: deployment/host.
   Reproducer: `ExecutionService` env is `{HOME, PATH}` only —
   inspect `src/factorist/execution.py` launch construction.
3. **Effective-model enforcement**: admission binds the exact
   selector and Delegist sends `--model` (`execution.py` argv
   construction); Factorist detects substitution only *after* the
   run, by inspecting the report's `model_selection`/`worker_usage`
   fields. That is post-hoc detection, not prevention: the runbook
   excludes observation-only routes from sensitive work and
   requires the route itself to enforce the exact model/account.
   Owner: route selection (P12-C evidence rules). Unresolved until
   a route proves enforcement.

Compatible isolated offline participant: mock ACP peer (current).
Separately authorized external runtime: **unresolved route**.

### Identity seam

Principals resolve from an operator mapping file by external ID
(CLI defaults to the OS user as a stand-in for a protected
session). There is no real session authentication, no OS-user
separation between host/verifier/worker, and mapping-file
protection is by convention (0600 in the runner). Minimum missing:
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
Reproducer: `env={"PATH": ...}`-only construction in
`src/factorist/oracle.py` / `execution.py` — environment is
minimal, network is untouched.

## Offline validation procedure

Anyone can re-derive this assessment without any provider:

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
  under real providers (see P12-C).
- Human usability of the conversation/operations views (P11 used
  scripted actors; a PM and independent reviewer must still walk
  the trial path unaided).
- Economic benefit of any kind.
