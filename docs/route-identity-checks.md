# Pre-dispatch account and route identity checks (target specification, D1–D3)

Basis: managing revision `116b955c3b8da927e37b8e164410a8b12a09f8ee`
(P12-G merged). This turns divergences D1–D3 from
[evidence rules](evidence-rules.md) into a testable target
contract for future admission changes, against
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
| Approved account | Operator approval (`required_account` in the admission payload — a Factorist-side field, **not** an Allocist contract field; today optional, D1) | `binding.account` and `resource.account` | Factorist payload only |
| Provider | Allocist binding, cross-checked to the resource document's `provider` | `resource.provider` | Both in pinned shapes |
| Agent | Binding `agent` = resource document `agent` (today), and catalog entry exists for it | `resource.agent`, catalog key | Both |
| Resource | Binding `resource` must identify an existing resource document and state entry | Input `resources`/`state.resources` | Both |
| Model ID | Binding `model` | `resource.model` | Both |
| Selector | Binding `selector` | `resource.selector`, catalog `selector`, discovery `advertised` list | All present |
| Profile | Binding `profile` | `resource.profile` and discovery `value.profile` (D3 checks today: neither) | All present in fixture shapes |
| Adapter version | Operator catalog `adapter_version` | Discovery `value.adapter_version` (D3: unchecked today); the input agent entry's `adapter_version` when present | Catalog is operator config; discovery/input values are in the fixture shapes |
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

1. `approved_account_missing` — approved account absent, blank,
   or non-string. (D1: today this is only checked when supplied.)
2. `binding_field_missing` — any required binding field
   (`resource`, `agent`, `model`, `selector`, `provider`,
   `account`, `profile`) absent, blank, or non-string.
3. `unsupported_binding` — catalog entry missing or incomplete
   (`launcher_agent`, `adapter_executable`, `adapter_version`,
   `selector`).
4. `account_mismatch` — binding account ≠ approved account, or
   binding account ≠ resource account.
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
adapter version) whose primary reason is `account_mismatch`
with all four reasons reported in order. (The catalog-selector
case necessarily moves selector, resource selector, and
advertised together to isolate the catalog check.)

## Existing behavior vs target

| Check | Today (`admission.py`) | Target (this spec) |
| --- | --- | --- |
| Approved account | Checked only if `required_account` supplied (D1 characterization test admits otherwise) | Mandatory; absent/blank denies |
| Provider/model/profile vs resource | Not cross-checked (D2 characterization admits) | Deny with field-specific reasons |
| Resource selector vs binding | Not compared (selector checked vs catalog/advertised) | Deny `resource_selector_mismatch` |
| Discovery profile/adapter version | Not compared (D3) | Deny `profile_mismatch` / `adapter_version_mismatch` |
| Agent vs resource, catalog selector, advertised, exact-selection | Checked | Retained with same reasons where they exist |
| Denial side effects | Evaluation persisted, nothing reserved/launched, no fallback | Retained |

Existing characterization tests
(`test_binding_account_unchecked_without_required_account_characterization`,
`test_resource_selector_not_crosschecked_characterization`,
`test_discovery_adapter_version_mismatch_admitted_characterization`)
remain as evidence of the current gaps; the reference evaluator
asserts the opposite target outcome for the same shapes. When a
future implementation closes D1–D3, those characterization tests
must be updated in the same change — they pin current behavior,
not desired behavior.

## Still unverified

Whether real Allocist decisions and host discovery/state always
carry these fields with these meanings at the pinned revisions
beyond the fixture shapes exercised here; that is pinned-contract
evidence to re-check at implementation time, not assumed.
