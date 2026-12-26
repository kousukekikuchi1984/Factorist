# P12 mediation audit — MD01–MD07 offline evidence (NO-GO for live)

This report closes the MD01–MD07 serial mediation series
(#198–#204). It is an **offline/synthetic** evidence audit only.
No live trial was run. #39 remains OPEN / BLOCKED / NO-GO.
D1–D7 remain unproved for live use. Nothing here authorizes a
live trial, a real client/provider call, or a trial-candidate
change.

## Exact offline commands

```sh
python3 -B -m unittest tests.test_product_mediation_md07_audit
python3 -B -m unittest tests.test_product_mediation_md01 tests.test_product_mediation_md02 tests.test_product_mediation_md03 tests.test_product_mediation_md04 tests.test_product_mediation_md05 tests.test_product_mediation_md06
python3 -B -m unittest discover -s tests
./scripts/check.sh
git diff --check
```

## Implemented path (end to end)

Protected opening (MD03 `MediationService`: frozen payload,
run-grant/24h-exclusive expiry, window coverage, mediated host
binding, independently resolved synthetic route fact) → MD02
ledger persistence (schema v22: generations/requests/append-only
events) → MD04 atomic slot allocation (one transaction, warning
at 80, cap 100, slot 101 never issued) → MD05 serialized delivery
(send-start marker revalidating route/stops/expiry/windows,
stop/resume serialization, latch-only resume) → MD06 recovery and
reconciliation (schema v23 arrivals/billing facts/settlements,
recovery scan, verified non-start release, single settlement) →
MD07 closure (generation closes only when every request is
`billed` or `released` and nothing is unresolved).

Counts stay distinct throughout: submitted, allocated (durable
slot), started (send-start marker), sink_returned, arrived
(independent endpoint only), billed (arrival + matching effective
billing fact, exactly once), refused, `unknown_exposure`
(started-not-returned), `unresolved_delivery`
(returned-without-arrival). Settlement never grants acceptance
and never settles the allowance reservation.

## Coverage map totals

Source of truth: `tests/fixtures/mediation-coverage-map.json`,
audited by `tests/test_product_mediation_md07_audit.py`
(mandatory entry set pinned in the test, independent of the
editable fixture; every mapped method discovered and strictly
executed once; skips/expected-failures/zero-runs/missing or
shadowed methods fail the audit).

- Entries: 37 (MD01 vectors V1–V17, MD01–MD06 acceptance items,
  MD07-E2E, MD07-REAL-ADAPTER)
- Unique mapped test methods strictly executed: 53
- Coverage: 37 `proved_offline`, 0 `partial_offline` entries —
  every entry's residual limit names what remains outside offline
  proof (see fixture). `proved_offline` means the cited reachable
  assertions executed and passed on synthetic evidence; it is
  never live proof.

## Real-adapter status

The pinned DelegistAdapter remains opaque on controlled routes:
opaque/observer-only paths are held before invocation with zero
launches and zero sink arrivals (`fanout_unenforceable`),
verified by the MD01/MD03 probes mapped as MD07-REAL-ADAPTER.
No real client compatibility, external enforcement, account, or
provider evidence was produced in this series.

## Remaining blockers (live use)

- Client compatibility (real Delegist/Allocist/Contextist client
  behavior on a mediated path): unverified.
- External enforcement at a real destination (non-bypassable
  mediation beyond the host sender): unverified.
- Account/provider evidence (real account class, zero-charge
  guarantee, billing source): unverified — synthetic resolver
  rows only.
- D1–D7 remain BLOCKED for live use. #39 remains OPEN / BLOCKED /
  NO-GO. Final live authorization remains with Astra and the
  owner; this audit confers none.
