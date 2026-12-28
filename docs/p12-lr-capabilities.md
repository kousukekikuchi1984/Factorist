# LR02 — Can either role use an exclusively mediated local runtime?

**No eligible route at this baseline.** A local process is worth investigating
because the host could own its input and observe its endpoint. Neither role
currently demonstrates that every inference request must cross the host's
sender. Keep the opaque path held with `fanout_unenforceable`. No client or
model was launched for this inventory. No provider or trial candidate was
selected. [LR plan](p12-live-readiness.md) · [Live gates](readiness-assessment.md#ten-live-gates)
· [Historical integration gaps](real-agent-gap-assessment.md).

## Revisions and evidence boundary

Source references below use paths and line numbers at these exact revisions.
Factorist is the managing source. The disposable target in the LR plan plays
no part in this audit. The [manifest](../workspace/manifest.json) still says
`candidate`. The [compatibility baseline](../workspace/compatibility.json)
uses the same three pins. Its CLI and fixture probes do not certify inference.

| Scope | Revision | Git format | Contract and implementation |
| --- | --- | --- | --- |
| Factorist, both roles | `9891b7b055ac062904a96440cbc6e15f646238d3` | SHA-1 | [Mediation contract](mediation-contract.md), [audit](mediation-audit.md), `src/factorist/mediation.py:232-254,322-339` |
| Delegist 0.1.0-alpha.2, coding | `fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a` | SHA-256 | `docs/architecture.md:3-7,41-51`, `docs/models.md:15-32,44-50`, `src/acp.rs:129-174,220-245` |
| Allocist 0.1.0, routing input | `891abe31e53b21dc17904e3a9c2707d5ab9d2d12` | SHA-1 | `contracts/v0.1/README.md:26-29,52-69`, `src/routing.rs:153-190`. Selects a catalog binding from supplied facts. The host must check the actual account and enforce any cap. |
| Contextist 0.1.0, context input | `9f16babe48b06df74608a25d75dcba05d53d1bf5` | SHA-1 | `docs/agent-operations.md:12-24,31-33,52-58`, `docs/architecture.md:12-13`, `src/agent.rs:268-313`. Work grants and command replay protect context operations. They confer no authority to send inference requests. |

Reasoning uses Factorist's in-process `ScriptedParticipant` at the managing
revision. There is no pinned external reasoning client or model build.
Coding uses the same revision's `DelegistAdapter`. Delegist specifies the
following executable versions in `src/doctor.rs:8-15` and release artifacts
in `scripts/provision-runtime.sh:10-45,83-88`. These are release pins, not
locally observed installations. Delegist's
`docs/worker-usage.md:25-27` cites these 40-hex SHA-1 source references.
The Codex binary packaging reference is `34d239dfa371e9bd3251a6f76a76a8950d56941a`.
We verified the references in the pinned documentation only. Upstream
checkout formats, installed builds and model weights were not inspected.

| Coding client | Delegist's prior setup observations (`docs/models.md:15-32`) | Usage and identity contract (`docs/worker-usage.md:15-20,66-70`) |
| --- | --- | --- |
| codex-acp 2.13.0 (`71ac83e8f1cef0ebf2d9d4187c534c8005ac2dd2`) | Session creation required authentication. Post-login selection unknown. | Root-thread aggregate supported. Session-model hint cannot attribute effective calls. |
| claude-agent-acp 0.116.0 (`e03a7ec7969fcce7953003e48482cfadcff003c8`) | Session acknowledged a selected value. | Main-loop and separate SDK model deltas supported. Last assistant label covers one observation. Do not add overlapping scopes. |
| opencode 1.19.6 (`f4e363c8295fa90a03dddc451882fffe8fbce357`) | Session reported a configuration change and acknowledgement. | Final assistant-message usage supported. Other messages may be absent. Prompt usage carries no effective model identity. |

Those historical setup probes sent no prompt. LR02 did not repeat discovery,
version probes or provisioning. Even session setup can touch native state or
the network. The three coding clients share the limitations below.

## Capability matrix

**Supported** means the indicated interface supplies that specific operation.
**Unsupported** means the inspected path cannot supply the required guarantee.
**Unknown** means the runtime behavior lacks evidence and must block eligibility.
The matrix describes source contracts. Existing synthetic observations follow it.

| Control | Reasoning role | Coding role | Evidence at the pins and owner of the gap |
| --- | --- | --- | --- |
| Model selection | Unsupported for inference. The name selects a participant. | Supported for an explicit advertised ID in the same session. Effective enforcement unsupported. | Factorist `cli.py:136-148`, `conversation.py:256-280`, `execution.py:1283-1287` under `src/factorist/`. Delegist `src/acp.rs:133-174`. Client owner must enforce the selected model. |
| Variant | Unknown real variant. No external participant is bound. | Unsupported as an independent strict variant control in the CLI. | Delegist `src/main.rs:62` and `src/models.rs:240`. Factorist `mediation.py:232-254` checks synthetic identity. Runtime owner must attest the exact variant. |
| Account binding | Unsupported for real accounts. | Unsupported end to end. Allocist checks a supplied account reference. | Allocist contract lines 26–29 and Factorist `mediation.py:238-254`. Host and billing owner must verify actual account, scope and zero additional charge. |
| Fallback | Unknown for any replacement participant. | Explicit selection can fail before prompting. Native fallback unknown for all three. | Factorist `conversation.py:256-280,330`, Delegist `docs/models.md:46-50`. Client owner must disable alternate destinations and substitutions. |
| Retries | Host supports replay without repeating a completed analysis. Internal retries unknown. | One ACP prompt per run supported. Repeating a task starts new work. Internal retries unknown. | Factorist `conversation.py:268-278`, Delegist `docs/architecture.md:41-51`. Host and client must prevent automatic resend after uncertain effects. |
| Fanout | Unknown behind an external participant. | Unsupported per-request bound through opaque Delegist. One prompt may hide multiple calls. | Factorist `execution.py:44-65,218-267,1120-1150`. Host must own every send and enforce limits before crossing. |
| Cancellation | Unsupported at the synchronous participant call. | ACP permission refusal can send cancel. Descendant shutdown and effect reversal unknown. | Factorist `conversation.py:330`, Delegist `src/acp.rs:220-245`, `docs/architecture.md:51`. Host must contain processes and reconcile effects. |
| Usage | Unsupported real metering from scripted analysis. | Scoped report supported as above. Full billable usage unknown. | Delegist `src/main.rs:397-418` and usage contract. Billing owner must provide independent, complete records. Missing usage is unknown. |
| Identity observations | Unknown for a real participant. | Requested and selected fields supported when available. Effective observation varies by client above. | Factorist `execution.py:1522-1534` and Delegist usage contract. Runtime owner must bind effective identity to each request. |
| Exclusive mediation | Unsupported by the in-process registration hook alone. | Unsupported for all three via the pinned opaque adapter. | Factorist `conversation.py:256-268,330`, `execution.py:44-65,1120-1150`, `mediation.py:322-339`. Deployment owner must exclude every alternate egress path and independently observe arrivals. |

## Existing offline observations

- `tests/test_product_conversation.py::HardeningTest::test_analyze_replay_does_not_rerun_participant`
  exercises replay with a test participant. It says nothing about an external
  runtime's internal calls.
- `tests/test_product_mediation_md01.py::MediationFanoutProbeTest::test_probe_opaque_route_denied_zero_invocations`
  and `tests/test_product_mediation_md03.py::MediationOpenTest::test_opaque_host_binding_denied_even_with_valid_fact`
  exercise denial before adapter invocation. A host fact alone cannot make
  an opaque adapter safe.
- `tests/test_product_mediation_md03.py::MediationOpenTest::test_unverified_exclusivity_and_charge_denied`
  and `tests/test_product_mediation_md03.py::MediationOpenTest::test_paid_account_fact_denied`
  cover the synthetic gate. Keep the MD12 durable start, unresolved exposure,
  independent arrival and settlement requirements. A return is insufficient.
  See the [MD21 reassessment](mediation-audit.md) for later corrections.

## Local-first investigation order

These are unselected deployment options. All real builds, capabilities and
costs remain unknown. The ranking reflects how much authority must be verified.

1. **Isolated local worker under host control.** Examine a single input pipe
   and a single observable endpoint first. Reasoning needs a bounded bundle
   and validated proposal. Coding also needs a way to mediate every internal
   request. No pinned implementation proves either path.
2. **Existing isolated local service behind a host-controlled relay.** Additional
   proof would have to cover service identity, other clients, alternate sockets,
   background retries and per-request accounting. No service was started.
3. **Local backend configured inside an ACP client.** The current coding
   boundary cannot count internal sends. This is last for investigation and
   remains ineligible. There is no equivalent external reasoning path today.

Carry unknowns forward as denials in LR03. If no plausible path exists or a
new interface, policy, pin or component change is necessary, return to Astra
at the [design checkpoint](p12-live-readiness.md#serial-delivery-and-decision-points).
No implementation or exception is approved by this ranking.

## Reproduce the inventory

From the managing revision, read `AGENTS.md` and the manifest first. The only
network step here fetches the pinned repositories into a fresh workspace.
Read the contracts listed above before inspecting source. Keep fetched trees
read-only. Do not run provisioning, discovery, adapters or inference.

```sh
ws=$(mktemp -d)
python3 -B scripts/fetch_workspace.py "$ws"
git rev-parse HEAD --show-object-format
for c in Delegist Allocist Contextist
do
  git -C "$ws/sources/$c" rev-parse HEAD --show-object-format
  git -C "$ws/sources/$c" status --porcelain
done
git -C "$ws/sources/Delegist" grep -nE 'session/(prompt|set_config_option|cancel)' HEAD -- src/acp.rs
git -C "$ws/sources/Allocist" grep -n 'pub fn route' HEAD -- src/routing.rs
git -C "$ws/sources/Contextist" grep -n 'AgentOperation::' HEAD -- src/agent.rs
git grep -nE 'ScriptedParticipant|fanout_unenforceable|mediation_exclusive' HEAD -- src/factorist
```

Compare each full HEAD and object format with the manifest and each HEAD with
the registry's baseline. All three matched at LR02 and all three status
outputs were empty. The offline checks use the existing fixtures only.
