# Delegist coding requests at the Factorist boundary

**Decision for #257: keep LR04 on hold.** Use a private proposal channel
in the [scripted worker](p12-scripted-worker.md) only. No pinned release
offers the required control. No component change, pin update, external
delivery, trial or activation is authorized. #39 stays OPEN / BLOCKED /
NO-GO and D1–D7 are unverified for live use.

## What the existing interfaces prove

Read-only comparison at Factorist `b03959ec7dfe7b6f326199755e46568c238ac96a`.
All Delegist revisions below use the repository's full SHA-256 IDs.

| Evidence | What it covers | Missing evidence |
| --- | --- | --- |
| [Manifest](../workspace/manifest.json) pin `fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a` | Delegist [architecture](https://github.com/kousukekikuchi1984/Delegist/blob/fafc9aabac3a890d990171e2d7a3becee2d7a40d447a06fe9a59742a31633e1a/docs/architecture.md), lines 3–9, and `src/acp.rs:123-150` specify a session with at most one prompt. `src/main.rs:63,402-408` bounds the receipt at 384 bytes and records optional usage in the report. | One prompt may cause multiple requests. Usage arrives after the fact. Neither authorizes a send. |
| Delegist main comparison `d77c3f0e38eb338500dd5edb7056319cb2a20b477ebdb9413f2c3d7b9a524bf6` | Same foreground limit in `docs/architecture.md:3`, prompt at `src/acp.rs:150` and receipt limit at `src/main.rs:63`. | No basis to change the Factorist pin or treat the adapter as mediated. |
| [Delegist PR 43](https://github.com/kousukekikuchi1984/Delegist/pull/43), open when inspected, head `0de87c52f4bad0b1693517d8392a4ef9cd37b63bff6726d949a2402da76372a5` against the main comparison | `examples/async_host.py` supervises local task execution. `examples/ci_watch.py` observes selected CI runs. | Claiming a task once cannot enforce one inference per slot. CI success is separate from artifact acceptance. |
| [Delegist PR 45](https://github.com/kousukekikuchi1984/Delegist/pull/45), open when inspected, head `fa98dd6679ea933912de8351f7b192b5e24271b1829346b7e6a10cab783c7273` based on PR 43 | `examples/dedicated_host.py` and `examples/grok_routine.py` deliver selected outcomes after explicit arming. | Delivery acknowledgement cannot prove inference intake, execution or acceptance. No notification path is used here. |

The two PR diffs leave the Rust dispatcher untouched. Treat their status as
a snapshot. The checked-out pin remains the only component baseline. Keep
the existing `DelegistAdapter` opaque denial in [execution.py](../src/factorist/execution.py).

## Private experiment

[scripted_delegist.py](../tests/scripted_delegist.py) models a future
coding client with a synchronous function. It is neither a supported CLI
option nor a transport. No process, real adapter, account or model is used.

1. Host setup takes a protected coding grant, an approved binding and an
   independent observation. Fixtures stand in for the authorities. Match
   attempt, session, dispatcher and client builds, protocol and snapshot
   digest exactly. Only the fictional build pair supports proposal-v1.
   Exact agreement on an opaque pair still denies. Bind the new generation
   and single-use identifiers in one transaction before constructing the
   worker. A conflicting registration rolls back. A committed registration
   without a surviving worker requires reconciliation, never automatic retry.
2. The peer receives only the callable `propose(name, operation)`. The name
   is 1–32 lowercase ASCII letters, digits or hyphens. Operations are
   `propose` and `revise`. The host supplies the session and input identity.
   The bounded [worker frame](../tests/scripted_worker.py) carries no
   destination, credentials, authority, retry, approval or cost fields.
   Replies contain session, proposal ID and disposition. Invalid frames
   return an empty ID. A slot grant is only a reservation.
3. Only the host driver calls `deliver_pending`. Match the current
   observation to the persisted generation binding again. The serialized
   host rechecks stops, expiry, active generation and outstanding exposure
   before committing one start. An observation mismatch holds the slot.
   A pending replay creates no new work. A different operation under the
   same ID conflicts. A role or session change invalidates the old channel.
4. The engine returns a correlation key. Confirm intake and billing separately
   as in #255. A settled replay reports the prior disposition only.
   No reply conveys model output or artifact acceptance. An interrupted
   exchange remains held through reopen. No fallback to ordinary ACP.

The test host assumes one driver, one disposable trial database and
trusted fixture inputs. Process isolation, concurrent binding updates,
signed provenance, executable verification and a real client returning
model data are outside this experiment. Python object boundaries cannot
contain an untrusted program.

## Reproduction and acceptance

From the repository root, 23 tests passed including the existing #255 and
LR03 controls and two product opaque-denial probes.

```sh
python3 -B -m unittest tests.test_p12_delegist_boundary tests.test_p12_scripted_worker tests.test_p12_lr03_eligibility tests.test_product_mediation_md01.MediationFanoutProbeTest.test_probe_opaque_route_denied_zero_invocations tests.test_product_mediation_md03.MediationOpenTest.test_opaque_host_binding_denied_even_with_valid_fact
```

[Seven channel tests](../tests/test_p12_delegist_boundary.py) observed the
following. Counts are starts / engine intake / confirmed arrivals / settlements.

| Case | Observed |
| --- | --- |
| Unsupported, missing or mismatched binding, wrong role or source | Zero worker launches, 0/0/0/0. |
| Oversize ID, control injection or retry operation | Invalid frame, zero slots, 0/0/0/0. |
| Two distinct proposals under one task, duplicate and conflicting replay | One worker, two distinct keys, 2/2/2/2. |
| Binding drift on each field, then owner stop | No send, 0/0/0/0. |
| Reused attempt or session and stale channel | Reuse denied, stale channel refused, replacement can reserve, 0/0/0/0. |
| Return before arrival confirmation and host restart | 1/1/0/0, old channel stale, no new worker or retry. |
| Abort between session insert and generation update | No binding, generation or worker created. After rollback a clean setup binds generation 1. |

## Decision needed before LR04

A separate Delegist proposal would need explicit opt-in negotiation before
launch, a client that defers **every** inference to the host, a bounded
correlated result channel, cancellation and a durable unknown outcome
without fallback. Preserve the existing CLI and receipt for unrelated
foreground work. Keep direct clients denied for controlled work even
if a supervisor or notifier is present. The deployment owner must
independently prove containment, exact build and effective identity,
engine intake and cost. Require an approved interface, a separately
reviewed component revision and a compatible pin before assuming any
new capability in #221. No change to Allocist or Contextist follows here.
