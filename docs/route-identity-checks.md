# Pre-dispatch account and route identity checks (target specification, D1–D3)

Basis: managing revision `116b955c3b8da927e37b8e164410a8b12a09f8ee`
(P12-G merged). This turns divergences D1–D3 from
[evidence rules](evidence-rules.md) into a testable contract,
implemented in admission by P12-M and hardened in P12-RM01/RM02/RM02-F
(schema v19/v20: plan-bound allowance policy and route
authority; see the RM02 note below), against
`src/factorist/admission.py` today and the pinned Allocist
contract at `891abe31e53b21dc17904e3a9c2707d5ab9d2d12`
(manifest): schema 0.1, algorithm 1; decision/binding fields per
the pinned `decision.schema.json` (mirrored by
`selected_decision()` in `tests/test_product_admission.py`), and
input/resource/discovery shapes per
`tests/fixtures/allocist-selected.input.json`. **No runtime
behavior changes here**: the test-only reference evaluator in
`tests/test_route_identity.py` implements the target on synthetic
fixtures only. Passing it proves nothing about production
admission.

## Model ID vs selector

Two different identifiers are easy to conflate:

- **Model ID** (`binding.model`, e.g. `m`): the provider model the
  binding claims to select. Admission records it, but dispatch
  (`ExecutionService`) runs Delegist with `--model <selector>`.
- **Selector** (`binding.selector`, e.g. `demo/m`): the launcher
  selection string actually dispatched. It is checked against the
  catalog and the advertised list today.

The target contract checks both, against their own authorities;
matching one never substitutes for matching the other.

## Authority map

Every identity field has exactly one authoritative source; other
mentions must agree with it. Fields absent from the pinned
Allocist contract or the current admission inputs are flagged,
not invented.

| Field | Authority | Must agree with | Present in pinned contract / inputs? |
| --- | --- | --- | --- |
| Approved account | Stored route authority on the approved plan revision (P12-RM02/RM02-F, schema v20); payload `required_account` is only a restatement hint (**not** an Allocist contract field), never the authority | `binding.account` and `resource.account` | Factorist plan only |
| Provider | Allocist binding, cross-checked to the resource document's `provider` | `resource.provider` | Both in pinned shapes |
| Agent | Binding `agent` = resource document `agent` (today), and catalog entry exists for it | `resource.agent`, catalog key | Both |
| Resource | Binding `resource` must identify an existing resource document and state entry | Input `resources`/`state.resources` | Both |
| Model ID | Binding `model` | `resource.model` | Both |
| Selector | Binding `selector` | `resource.selector`, catalog `selector`, discovery `advertised` list | All present |
| Profile | Binding `profile` | `resource.profile` and discovery `value.profile` (checked since P12-M) | All present in fixture shapes |
| Adapter version | Operator catalog `adapter_version` | Discovery `value.adapter_version` (checked since P12-M); the input agent entry's `adapter_version` when present | Catalog is operator config; discovery/input values are in the fixture shapes |
| Launcher / adapter executable | Operator catalog only (no binding counterpart) | — (recorded into admission) | Operator config |
| Exact-selection enforcement | Resource `capabilities.exact_selection` **and** discovery `value.selection_supported` | Both must be `true` | Both present |

Freshness of the underlying evidence (expiry, snapshot age,
availability) is specified in
[evidence freshness](evidence-freshness.md) and is not
re-specified here; this
contract's `admit_candidate` means identity checks pass, with
freshness checked separately.

## Deterministic rejection reasons (target)

Checks evaluate in this order; the evaluator reports **all**
applicable reasons in this order and the primary reason is the
first. Missing/blank fields suppress equality checks that would
double-report them.

1. `route_authority_missing` — no stored route authority on the
   approved plan revision. (P12-RM02-F: denies before routing even
   when caller documents agree; payload hints never substitute.)
2. `binding_field_missing` — any required binding field
   (`resource`, `agent`, `model`, `selector`, `provider`,
   `account`, `profile`) absent, blank, or non-string.
3. `unsupported_binding` — catalog entry missing or incomplete
   (`launcher_agent`, `adapter_executable`, `adapter_version`,
   `selector`).
4. `unapproved_account` — stored route authority exists and the
   payload `required_account` or binding account differs from
   the approved account.
4aa. `route_authority_mismatch` — stored authority malformed
   or digest-mismatched.
4b. `account_mismatch` — binding account ≠ approved account, or
   binding account ≠ resource account. With stored route
   authority, a payload `required_account` differing from the
   approved account (or a selected binding account differing
   from it) reports `unapproved_account` instead, before
   routing / at selection; a malformed or digest-mismatched
   stored authority reports `route_authority_mismatch`.
5. `resource_identity_mismatch` — resource/state missing, or
   resource `agent` ≠ binding `agent`.
6. `provider_mismatch` — binding provider ≠ resource provider.
7. `model_mismatch` — binding model ≠ resource model.
8. `resource_selector_mismatch` — binding selector ≠ resource
   selector. (Distinct from the catalog check below.)
9. `selector_mismatch` — binding selector ≠ catalog selector.
10. `profile_mismatch` — binding, resource, and discovery
    profiles do not all agree, or a required discovery/resource
    profile is missing (missing evidence cannot agree).
11. `adapter_version_mismatch` — catalog, discovery, and (when
    present) input-agent adapter versions do not all agree, or
    the discovery adapter version is missing.
11b. `binding_not_permitted` — stored route authority exists and
    no permitted-bindings entry matches the selected binding
    (adapter_version compared against the catalog entry).
12. `selection_unenforceable` — observation-only selection:
    `exact_selection` is not `true`, discovery
    `selection_supported` is not `true`, or discovery `complete`
    is not `true` (incomplete/truncated discovery cannot
    establish anything).
13. `selector_not_advertised` — binding selector ∉ discovery
    advertised list, or the advertised value is not a list
    (fail closed).

Missing authorities suppress dependent checks, mirroring
admission's cascade: a missing resource reports
`resource_identity_mismatch` without also reporting
resource-dependent mismatches, and a missing catalog entry
suppresses catalog comparisons. Resource and catalog resolution
are keyed (`binding.resource`, `binding.agent`); an entry under
the wrong key is missing, not matching.

On **any** denial the expected effect is zero: no reservation, no
dispatch intent acted on, and no fallback to another candidate
(Factorist admission already has no fallback loop; Allocist
recommends, Factorist decides). The evaluation is persisted with
the primary reason, as today.

## Fixtures and cases

`tests/fixtures/route-identity-cases.json` carries one fully
matching authority document and synthetic mutations: absent/blank
approved account, account mismatch (approved and resource),
provider/agent/resource (+ resource-key)/model mismatch,
resource-selector and catalog-selector mismatches, catalog-key
mismatch, profile mismatches (binding-vs-resource and
binding-vs-discovery), adapter-version mismatches (discovery,
input-agent, missing discovery), observation-only selection
(both flags), incomplete discovery, non-list advertised list,
selector not advertised, missing catalog entry, a blank binding
field, and one multi-mismatch case (account + provider + model +
adapter version) whose primary reason is `unapproved_account`
(binding account differs from stored authority) with all five
reasons reported in order. (The catalog-selector
case necessarily moves selector, resource selector, and
advertised together to isolate the catalog check.)

## Product implementation (P12-M) vs prior behavior

Implemented in `AdmissionService.admit`: the approved route
authority is mandatory before routing (`route_authority_missing`
since P12-RM02-F; previously `approved_account_missing`), and
the Selected branch now denies `account_mismatch` (approved and
resource account), `provider_mismatch`, `model_mismatch`,
`resource_selector_mismatch`, `profile_mismatch`, and
`adapter_version_mismatch`, with zero reservations on denial.
Product check order is: route-authority presence (pre-routing),
catalog completeness, catalog selector, approved account,
resource identity, resource account, provider, model, resource
selector, profile, adapter version, then the pre-existing
freshness/selection/advertised checks — every denial reserves
nothing and falls back to nothing, so overlapping mismatches
deny under the first applicable product reason. The earlier characterization tests
were updated in the same change to assert these denials
(`test_absent_hint_uses_trusted_binding`,
`test_binding_mismatches_denied_account_first`,
`test_provider_model_profile_resource_account_mismatches_denied`,
`test_resource_selector_mismatch_denied`,
`test_discovery_adapter_and_profile_mismatch_denied`); the
test-only reference evaluator remains the specification oracle
and is not imported by the product.


## Plan-bound authority (P12-RM02, schema v20)

Since P12-RM02 an approved plan revision may carry route
authority (`plans.route_authority_json` + digest): the approved
account and permitted bindings (resource/agent/provider/model/
selector/profile, plus catalog `adapter_version`) resolved
from protected plan approval, bound into `plan_digest`.
Admission then resolves the account from the stored authority
exclusively — a payload `required_account` may only restate it
(`unapproved_account` before routing), and consistent changes
across payload, resource document, and binding still deny
because the authority is unchanged. Selected bindings outside
every permitted entry deny `binding_not_permitted`. Stored
authority that fails self-certification denies
`route_authority_mismatch`. Legacy plans without stored
authority deny at admission (`route_authority_missing`) and hold
at dispatch; amends omitting the authority inherit it under an
unchanged budget digest and must restate it under a changed
budget. Dispatch revalidates digest, approved account, and
constrained binding fields against the admission. Permitted
bindings are conjunctive partial constraints: fields a binding
omits are unconstrained by that entry (other admission checks
still apply); `account` is not a binding field, so account
identity is enforced via `approved_account`, not an
account-observation requirement through bindings.

## Still unverified

Whether real Allocist decisions and host discovery/state always
carry these fields with these meanings at the pinned revisions
beyond the fixture shapes exercised here; that is pinned-contract
evidence to re-check at implementation time, not assumed.
