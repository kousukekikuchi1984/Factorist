# LR03 — Offline route eligibility

**HOLD LR04 for Astra.** See the [local worker proposal](p12-local-worker-design.md).
Neither role has a demonstrated mediated inference
path at the [LR02 pins](p12-lr-capabilities.md). An isolated worker is worth
investigating, but there is no pinned interface that makes the host the
only possible sender. No route is selected. #39 remains OPEN / BLOCKED /
NO-GO. This assessment grants no authority to run even a local model.

## Route decisions

The test-only table in [EligibilityTest](../tests/test_p12_lr03_eligibility.py)
checks role and route before evidence. These are the observed outcomes of
`test_route_denials_even_with_complete_facts`, even when supplied with a
complete fictional evidence set. Every case had zero process starts.

| Role | Route | Result | Missing capability and owner |
| --- | --- | --- | --- |
| Reasoning | scripted | `no_inference_client` | Factorist's scripted participant does not bind an inference runtime. |
| Coding | delegist | `fanout_unenforceable` | Delegist's pinned Codex, Claude and OpenCode adapters cannot prove host control of every internal request. |
| Coding | acp-local | `fanout_unenforceable` | A client owner must exclude internal retries and alternate destinations even with a local backend. |
| Both | opaque | `fanout_unenforceable` | An adapter's declaration cannot establish exclusive delivery. |
| Both | isolated-worker | `exclusive_mediation_unproven` | Runtime and host owners must establish a sole input path and independent endpoint observation. |
| Both | local-relay | `exclusive_mediation_unproven` | Deployment owner must also exclude alternate sockets, clients and background requests. |
| Both | other | `unknown_route` | No recognized binding. |
| Unknown | any | `unknown_role` | No approved profile. |

Only the fictional `synthetic` route proceeds to evidence checks. The labels
above and below describe the offline table. Product probes use their own
denial codes. No product admission, generation or sender is created by the table.

## Synthetic input and observed decisions

At tick 10 each fact is scoped to one role, observed at 9 and expires at 11.
The table reads the following protected expectations in order and returns
the first failing field. Source labels stand in for independent authorities
in a fixture. A label supplied by a real client would prove nothing.

| Field | Required source | Reasoning | Coding |
| --- | --- | --- | --- |
| account | owner | account-r | account-c |
| model | runtime | model-r | model-c |
| variant | runtime | variant-r | variant-c |
| identity | observer | effective-per-request | effective-per-request |
| policy | owner | policy-r7 | policy-c3 |
| mediation | host | exclusive | exclusive |
| charge | billing | integer 0 | integer 0 |

- `test_complete_only_qualifies_offline` returned `qualified_offline` for
  both exact profiles. This result cannot authorize work.
- `test_one_field_at_a_time` exercised 98 denials (2 roles × 7 fields ×
  7 changes). For every field the actual reason equaled the field name,
  a colon and the suffix below. Each case starts from the complete profile.
- `test_zero_requires_explicit_integer_evidence` rejected false, null,
  "free", "0" and floating-point zero for each role as `charge:contradictory`.
  The integer convention is specific to the synthetic input.

| Single change | Observed suffix |
| --- | --- |
| Remove fact | missing |
| Replace source with adapter | untrusted |
| Substitute the other role | untrusted |
| Mark support false | unsupported |
| Expire at tick 10 | stale |
| Observe at tick 11 with expiry 12 | stale |
| Substitute "other" or charge 1 | contradictory |

Each evaluation intercepts `subprocess.Popen` and asserts zero calls.
There is no in-process client in this table. These results test the rules,
not isolation of an actual deployment. Independent product controls below
check the existing implementation on synthetic inputs.

## Reproduce and decide

```sh
python3 -B -m unittest tests.test_p12_lr03_eligibility tests.test_product_admission tests.test_product_mediation_md03 tests.test_product_mediation_md01.MediationFanoutProbeTest.test_probe_opaque_route_denied_zero_invocations
```

Observed 76 passing tests. Admission rejected stale facts and account
mismatch. MD03 rejected a mismatched policy, an opaque binding even with
a valid fact, missing exclusivity and positive charge. Denied opens added
no generation or adapter invocation. The MD01 opaque probe recorded zero
invocations. The [mediation contract](mediation-contract.md) still requires
durable send-start, independent arrival and billing evidence, unresolved
exposure holds and single settlement. No synthetic decision replaces these.

At the [design checkpoint](p12-live-readiness.md#serial-delivery-and-decision-points),
review the two blocked cases first: scripted reasoning has no real client
and the opaque coding probe refuses before invocation. Request a separate
design decision on a host-controlled worker boundary for both roles before
LR04. Do not infer enforcement from CLI compatibility or change a component
or pin here. D1–D7 remain unverified for live use. No live trial was run.
