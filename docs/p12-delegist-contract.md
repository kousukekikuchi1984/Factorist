# Proposed Delegist per-inference mediation contract

**Decision: keep LR04 on hold.** This is a Factorist design and an offline
conformance experiment following [#258](p12-delegist-boundary.md). No CLI,
receipt, public protocol, pin or runtime change is made here. No live trial
was run. #39 remains OPEN / BLOCKED / NO-GO. D1–D7 remain unverified.

## Evidence snapshot

Factorist base `8a4943baed77b915649ebdeb248b7b0223d08ccb`.
The three comparison points below are read-only. Delegist uses SHA-256.

- [Pinned alpha.2](https://github.com/kousukekikuchi1984/Delegist/blob/fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a/docs/architecture.md)
  at `fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a`
  was clean and matched the [manifest](../workspace/manifest.json).
- [Main at inspection, alpha.3](https://github.com/kousukekikuchi1984/Delegist/blob/d77c3f0e38eb338500dd5edb7056319cb2a20b477ebdb9413f2c3d7b9a524bf6/src/acp.rs#L143-L150)
  at `d77c3f0e38eb338500dd5edb7056319cb2a20b477ebdb9413f2c3d7b9a524bf6`
  has the same relevant boundary. Compare both revisions at
  `Cargo.toml:3`, `docs/architecture.md:3–9`, `src/main.rs:63`,
  `src/acp.rs:143–168` and `docs/models.md:46–50`. Delegist selects a
  requested advertised value before its single ACP prompt. The client
  controls downstream inference. Neither dispatcher supplies a host veto
  for every internal call.
- [PR 43](https://github.com/kousukekikuchi1984/Delegist/pull/43) remained open
  at `0de87c52f4bad0b1693517d8392a4ef9cd37b63bff6726d949a2402da76372a5`
  on that main. [PR 45](https://github.com/kousukekikuchi1984/Delegist/pull/45)
  remained open at `fa98dd6679ea933912de8351f7b192b5e24271b1829346b7e6a10cab783c7273`
  on PR 43. The reviewed heads match the #258 snapshot. Supervising a task
  once and delivering an outcome once address different units from an
  inference. Neither pilot was run or modified.

## Minimum additional behavior for a future opt-in client

Keep ordinary foreground `run`, `models`, the 384-byte receipt limit and
existing exit classifications intact. A separate negotiated mode would need
its own component review. Do not put a permit, endpoint, model proof or
retry instruction into a receipt. Never silently downgrade a controlled
attempt to ordinary foreground execution.

| Owner | Required behavior |
| --- | --- |
| Host | Before launch, require a protected grant and independent evidence of exact client and dispatcher builds, isolation, destination, current policy, approved identity, zero-cost guarantee and sole-sender enforcement. Deny missing or opaque routes with zero launches. |
| Delegist | Bind the approved attempt to a fresh private channel and client instance. Require a version match before any prompt. Reject unsupported negotiation and close without prompting. Relay bounded proposals and correlated dispositions. No credentials, endpoint selection, inference or resend. |
| Client | Defer **each** inference, including nested work, to the channel. Wait for its matching result. No direct network or local model access, alternate tools, background work, batching, fallback or automatic retry. A capability declaration alone cannot enforce this. |
| Host sender | Freeze and validate input. Allocate and persist one slot, then consume a single-use permit and commit start before crossing. Recheck grant, scope, identity, limits, expiry and stops at both boundaries. Never hold a database transaction across I/O. |
| Independent observers | Bind actual engine intake, effective identity and cost evidence to the same request. Neither the worker nor a sender return may create these facts. Keep artifact verification independent. |

The existing [private callable](../tests/scripted_delegist.py) models only
a small part of this exchange. The prospective logical messages are:

1. **Bind** the protected trial, generation, role, attempt, session, protocol,
   build pair, policy and input digests. The host derives scope from the
   channel. A peer cannot assert or replace these fields.
2. **Propose** a session-local ID and bounded operation over approved input.
   The host stores a canonical fingerprint and maps the proposal to a
   durable request key before a positive response. Include the full
   effective input and operation parameters in that fingerprint. Reject
   malformed, unknown or oversized fields before allocating.
3. **Reply** with the bound session, proposal ID and disposition. An
   allocation acknowledges a reservation only. A future output reply
   also needs a bounded payload, recomputed digest and matching effective
   identity. Reject unsolicited, conflicting and cross-session replies.
   The fixture returns dispositions only.
4. **Stop or query** through the host. A stop fences subsequent starts.
   Querying a disposition cannot launch work. Reconnect by durable key,
   never by minting a new ID for an uncertain request.

## Failure, concurrency and restart

Use the [mediation contract](mediation-contract.md) for distinct lifecycle
counts. Share one durable trial cap across attempts, role changes and
restarts. Warn once at 80, permit at most 100 allocations or the tighter
authorized limit, and allow at most one in flight. Serialize duplicate
claim, slot allocation, stop and start at their respective commit points.
A second contender must see the committed decision or refuse. A stale
owner cannot resume a prior generation. Clearing a stop starts nothing.

| Last evidence | Required disposition |
| --- | --- |
| Same scoped ID and fingerprint | Return the prior disposition. No new invocation. Changed content is a conflict. |
| Allocation with no start | Hold until independently verified no-start release. Never infer release from a lost worker. |
| Start without confirmed return | Unknown effect. Retain exposure even if intake is known. Fence replacements and never retry. |
| Return without intake confirmation | Unresolved delivery. Preserve the slot across restart. Wait for independent confirmation. |
| Intake with missing or conflicting identity or cost | Hold output and further work. Preserve evidence for reconciliation even when the CLI completed. |
| Matching confirmation, return and independent zero bill | Settle the request once. Keep allowance settlement and artifact acceptance separate. |

A process timeout, disconnect, cancellation or ambiguous write after start
cannot establish non-delivery. Report an indeterminate execution through
the existing unknown path when execution itself is unknown. A valid
completed receipt may coexist with a host hold. Preserve both records.
No exactly-once transport guarantee is inferred from the ledger.

## Model selection limits

[Model evidence](https://github.com/kousukekikuchi1984/Delegist/blob/d77c3f0e38eb338500dd5edb7056319cb2a20b477ebdb9413f2c3d7b9a524bf6/docs/worker-usage.md#L66-L70)
distinguishes requested and selected values, prompt attempt and limited
effective observations. A same-session advertised match or setter
acknowledgement establishes the selected configuration at that point.
It does not attest the provider, account, variant or every effective call.
Omitting the selector gives no explicit selection guarantee. A last
assistant label or aggregated usage cannot fill this gap.

Before a controlled send require selection and trusted observation support.
Afterward require independent, fresh facts matching the full request scope,
provider, account, model and variant. Missing or substituted facts hold the
outcome. In particular, a successful receipt cannot upgrade the identity.

## Offline acceptance and limits

[Fixed transcripts](../tests/fixtures/delegist-mediation.json) specify
each action, expected disposition and cumulative counts in order:
worker launches, allocations, durable starts, observed fake engine intake,
confirmed arrivals and settlements. The [independent test module](../tests/test_p12_delegist_conformance.py)
reads these expectations separately from the unchanged #258 harness. It
counts endpoint calls and intake keys and queries the host ledger at each
step. The identities are fictional. Use a temporary store only.

```sh
python3 -B -m unittest tests.test_p12_delegist_conformance tests.test_p12_delegist_boundary tests.test_p12_scripted_worker tests.test_p12_lr03_eligibility tests.test_product_mediation_md01.MediationFanoutProbeTest.test_probe_opaque_route_denied_zero_invocations tests.test_product_mediation_md03.MediationOpenTest.test_opaque_host_binding_denied_even_with_valid_fact
```

Observed 28 passing tests, including the following five new checks.

| Test | Observed result | Evidence boundary |
| --- | --- | --- |
| no opaque fallback | All six counts zero | Fixture build denial plus existing product controls in the command |
| crossing without return | After restart and independent bill: 1 / 1 / 1 / 1 / 1 / 0. Unknown exposure, no resend. | Exception injected after fake intake. No OS crash. |
| return before confirmation | 1 / 1 / 1 / 1 / 0 / 0 until delayed confirmation, then 1 / 1 / 1 / 1 / 1 / 1 even after replay. | In-memory observer survives host connection replacement. |
| duplicate claims for the same attempt at the last slot | Two independent SQLite connections raced for the same attempt after 99 settled slots. One worker won, one lost, one warning, exactly 100 distinct ordered intakes, slot 101 denied after reopen. | Tests contention for one attempt. Separate concurrent attempts and distributed locking remain unproven. |
| identity vectors | One complete offline match and eleven negative vectors, plus omission of each field. | Proposed decision rule only. The #258 peer has no effective-model observation channel. |

The 28-test command runs the race once. In a separate manual check, all
20 repetitions passed with fresh stores. This is additional local evidence
outside the standard CI test count. Reproduce it with:

```sh
python3 -B - <<'PY'
import unittest
from tests.test_p12_delegist_conformance import TranscriptTest
name = "test_competing_claims_for_same_attempt_at_last_slot"
suite = unittest.TestSuite(TranscriptTest(name) for _ in range(20))
raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
PY
```

## Before considering a machine test

**Not ready for machine validation.** First agree with the component
owners on optional channel negotiation, client support, result framing,
cancellation and recovery ownership. Require separately reviewed builds
and compatible pins. Use scripted peers to verify isolation and denial of
alternate paths, duplicate and late replies, stop during delivery, hostile
inputs, process loss and simultaneous distinct attempts. Independently
demonstrate per-request identity and cost evidence. Reassess feasibility
with Dot before reopening LR04. Ask the owner for explicit environment
and execution authorization before any real client, VM or inference.
These tests provide no such authorization. #39 stays OPEN / BLOCKED / NO-GO.
