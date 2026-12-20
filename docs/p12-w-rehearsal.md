# P12-W synthetic rehearsal and D1–D7 coverage map

> RM13 update: this rehearsal remains the synthetic lifecycle evidence.
> The full 40-criterion (#73-#84) mapping and D1-D7 reassessment are in
> [`docs/p12-rm13-coverage-matrix.md`](p12-rm13-coverage-matrix.md).
> RM09-RM12 corrections (observed settlement, exact handoff source
> binding, evaluation-vs-acceptance expiry separation, scoped continuity
> evidence) are reflected in product code and CI-discovered tests.
>
> AC11 update: `tests/test_product_full_lifecycle_ac11.py` rehearses
> the same logical admission/attempt through reservation, bounded
> sends, observed identity, independent verification, Contextist
> observation, seven-record reconciliation, settlement, and
> artifact acceptance with identifier/digest continuity asserted at
> every transition; implementation authority is then expired
> (actual execution denial with zero new sends), the frozen
> snapshot is separately owner-approved, read access is denied
> before approval and after approval alone, granted explicitly
> without renewing implementation rights, and denied again after
> evaluation completion and after expiry — including after reopen.
> Prior rehearsals above remain intact.

This document records the offline rehearsal added by P12-W
(`tests/test_product_rehearsal_p12w.py`) and maps divergences
D1–D7 to product tests and remaining external dependencies.
It grants no live-trial authority. The readiness verdict
remains **NO-GO**; issue #39 (live evaluation) stays open and
blocked.

## Rehearsal outline

Positive trace (synthetic principals, fake Delegist/Allocist,
fake clock `NOW`):

1. Admission of W2 with a windowed allowance policy commits a
   durable reservation (P12-L/O/P gates in `admission.py`).
2. Bounded execution launches the fake sender exactly once per
   attempt; identity evidence is classified (P12-Q).
3. Verification passes; seven-record reconciliation matches
   and settles the reservation exactly once (P12-R).
4. A handoff snapshot is generated, owner-previewed, approved
   for the replacement reader, and issued a scoped read grant
   (P12-S/T/U). Reads happen before acceptance, because
   evaluation completion ends reader access by design.
5. The new reader answers the two continuity questions from
   MCP payload alone: (Q1) which work/plan/request the
   snapshot belongs to — from scoped citations; (Q2) the
   verification result and tree digest — from frozen snapshot
   content. No previous chat is involved. These are the
   snapshot-answerable analogues of the trial continuity pair
   in `docs/product/trial.md` ("Can I now pin a 12-character
   revision? Has the change shipped?"), which remains the
   P11 runner's question pair (`tests/run_product_p11.py`);
   the snapshot carries work identity and verification/tree
   evidence, not manifest pins or release status.
6. State survives restart (reopened store: settled
   reservation, grant, digest unchanged). Fake-clock expiry
   and revocation then end access; independent acceptance
   seals the flow afterwards.

Negative traces, each asserting actual fake-sender counts and
durable state:

| Trace | Denial | Launch count |
| --- | --- | --- |
| Missing authority (non-owner preview, participant self-approval, ungranted MCP read) | `Forbidden` / `self_approval` / `handoff_access_denied` | unchanged |
| Stale evidence (snapshot age over bound) | `stale_snapshot`, no admission row | 0 |
| Quota exhaustion (bound over window denominator) | `insufficient_capacity`, no reservation row | prelude only |
| Model substitution (`selected_after` differs) | held `model_substitution` | 1 (held after launch) |
| Unmatched charges (billing line missing) | reconciliation `unresolved`, reservation stays `outstanding`, acceptance refused | 2 |
| Changed snapshot (tampered content / wrong digest) | `snapshot_digest_mismatch` / `handoff_digest_mismatch` | unchanged |
| Revoked / expired access | `grant_revoked` / `grant_expired` via MCP | unchanged |

## D1–D7 mapping

Reference behavior means the pinned component contract;
product checks are Factorist enforcement; synthetic adapters
are the offline stand-ins; external effects remain
unverified by design.

| ID | Divergence | Product check (primary tests) | Class | Remaining external dependency |
| --- | --- | --- | --- | --- |
| D1 | Approved account optional | `test_product_admission.py` / `test_product_route_binding_dispatch.py` (`route_authority_missing` before routing, P12-RM02-F) | product check | Approved account is bound once on the plan revision (operator-approved) |
| D2 | Binding vs resource document | `test_product_admission.py`, `test_route_identity.py` | product check over Allocist reference output | Real Allocist routing output equality in live runs |
| D3 | Adapter version/profile consistency | `test_product_admission.py`, `test_route_identity.py` | product check | Real discovery adapter behavior |
| D4 | Report presence ≠ identity | `test_model_identity_verdict.py`, `test_product_execution.py`, `test_product_rehearsal_p12w.py` (identity present; substitution held) | product check over Delegist reference reports | Provider/account observations are unavailable in pinned reports (advisory only) |
| D5 | No external launch/billing keys in schema | `test_product_reconciliation.py`, `test_product_rehearsal_p12w.py` | product check with synthetic adapters | Real provider billing/launch records; key custody stays with the operator |
| D6 | Snapshot-age bound opt-in/unset | `test_product_admission.py` (`stale_snapshot`, boundary admitted), `test_product_rehearsal_p12w.py` (stale trace) | product check (operator-configured bound) | Operator sets and reviews the bound; clock trust |
| D7 | Freshness evidence optional | `test_product_admission.py`, `test_product_execution.py` | product check | Allocist availability/discovery evidence freshness in live runs |

Operator rehearsal (this document and the P11 runner,
`tests/run_product_p11.py`) exercises the operator-facing
sequence offline. It does not verify external effects:
provider sends, billing accuracy, real MCP clients, OAuth
identity binding, and credential issuance remain unverified
and unauthorized.

## Exact offline commands

```sh
python3 -m unittest tests.test_product_rehearsal_p12w
./scripts/check.sh
# Existing P11 rehearsal (unchanged; also a CI job):
python3 tests/run_product_p11.py
```

CI discovers the rehearsal through the standard unittest
discovery in `./scripts/check.sh` and the CI workflow jobs.

## Unresolved prerequisites (no exception granted)

- **Authorization timing:** the live trial needs an explicit
  trial authorization decision (scope, window, operator
  principals) recorded before any provider send. None exists;
  #39 remains blocked. Offline approval/grant semantics
  (P12-T/U) do not substitute for it.
- **Credentials:** provider/Delegist/Allocist credentials,
  billing access, and any MCP transport authentication
  (for example OAuth-bound identity for remote exposure)
  must be provisioned by the operator outside Git. Nothing
  in this repository issues or holds them.
- **External evidence:** D4 provider/account observations
  and D5 billing records need real sources in a live run;
  synthetic records prove only the product joins and gates.

## Readiness

**NO-GO.** Synthetic/offline success never converts to live
authority. Stop after P12-W; #39 stays open.
