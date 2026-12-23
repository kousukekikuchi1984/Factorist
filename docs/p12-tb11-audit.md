# P12-TB11 final audit (offline / NO-GO)

This audit closes the offline trust-boundary redesign (#168–#178,
TB01–TB11). It reassesses every acceptance position against
independent synthetic product evidence. **No live trial was run.**
Synthetic outcomes are not real provider proof. #39 remains
OPEN / BLOCKED / NO-GO. Approval of this audit confers no trial
authority; final independent acceptance remains with Astra and
the owner.

Audited automatically by `tests/test_product_tb11_audit.py`
(matrix counts/sequence, referenced-path existence, the 33-position
table below, duplicate/shadowed test methods, vector statuses, and
programmatic lifecycle + fresh-reader runs).

## Exact offline commands

```sh
./scripts/check.sh
python3 -m unittest discover -s tests
python3 -B -m unittest tests.test_product_tb11_audit tests.test_trust_boundary_vectors
python3 tests/run_integration_fetch.py
python3 tests/run_integration_clis.py
python3 tests/run_integration_blocked.py
python3 tests/run_integration_acceptance.py
python3 tests/run_integration_recovery.py
python3 tests/run_integration_handoff.py
python3 tests/run_integration_contention.py
python3 tests/run_compatibility.py
```

## Correlated lifecycle, negative traces, fresh reader

- One correlated lifecycle: `tests/test_product_full_lifecycle_ac11.py`
  (`test_one_attempt_full_lifecycle_continuity`) runs reservation,
  bounded execution, independent verification, seven-record
  reconciliation/settlement, acceptance, snapshot/owner approval,
  read grant and expiry for one attempt. The TB11 audit test runs
  it programmatically and requires success.
- Seven negative traces: `tests/test_product_negative_traces_ac12.py`
  (`test_trace_missing_authority_reopen`, `test_trace_stale_evidence_reopen`,
  `test_trace_quota_exhaustion_reopen`, `test_trace_model_substitution_reopen_replay`,
  `test_trace_unmatched_charges_reopen`, `test_trace_changed_snapshot_reopen`,
  `test_trace_revoked_access_reopen`), each reopening immediately
  after the trace and asserting balances/slot/holds/access. The
  audit test verifies exactly these seven trace methods are
  discovered; the full offline suite executes them.
- Fresh local MCP reader + original questions:
  `tests/test_product_handoff_scoped_evidence.py`
  (`test_fresh_reader_answers_both_questions_from_mcp_only`) answers
  verbatim “Can I now pin a 12-character revision?” and “Has the
  change shipped?” from the granted local MCP response only, with
  scoped citations and no previous chat. The audit test runs it
  programmatically. The questions also appear verbatim in
  `docs/product/trial.md`.
- Authority separation is exercised across the lifecycle, handoff
  approval/grant/evaluation, and scoped-evidence suites:
  implementation authority (execute grant), owner approval,
  read grant, grant expiry/evaluation completion, and artifact
  acceptance are distinct checks; none substitutes for another
  (`tests/test_product_handoff_evaluation.py`,
  `tests/test_product_handoff_grants.py`,
  `tests/test_product_full_lifecycle_ac11.py`).

## TB chain (#168–#178)

| Step | Issue | PR | Squash commit | Vector(s) | Primary evidence |
| --- | --- | --- | --- | --- | --- |
| TB01 | #168 | #179 | `63823d8a700eaa7f078dab9877dfeb848237101d` | TB-V01 | `tests/test_trust_boundary_vectors.py` |
| TB02 | #169 | #180 | `c2f8d64676aeda4b0aca5c01719014e549437984` | TB-V01 | `tests/test_product_trust_boundary_resolver_tb02.py` |
| TB03 | #170 | #181 | `33efa72d286365086832ad3c5631f76b6f7bbf1e` | TB-V02, TB-V11 | `tests/test_product_route_binding_dispatch.py` |
| TB04 | #171 | #182 | `c52c5dd7e06fa5384f12e87941a8e4d10dfaadfd` | TB-V03 | `tests/test_product_negative_traces_ac12.py` |
| TB05 | #172 | #183 | `b5f88387f3447f0a522faac7f4294aaa034bb1cd` | TB-V04, TB-V12 | `tests/test_product_allowance_window_attribution.py` |
| TB06 | #173 | #184 | `d70d0b473c1d246ca2a83df786caead09ac1c707` | TB-V05 | `tests/test_product_latch_origin.py` |
| TB07 | #174 | #185 | `3e0ba2a999dacc9525701f098f9f305754130920` | TB-V08 | `tests/test_product_tb07_dispatch_release_races.py` |
| TB08 | #175 | #186 | `51ebd52978468b2458eeec576c42e849ee58a040` | TB-V06 | `tests/test_product_tb08_source_contents.py` |
| TB09 | #176 | #187 | `fa386b2a2eaba432fcda56fd470500577ddd4312` | TB-V07 | `tests/test_product_tb09_correction_replacement.py` |
| TB10 | #177 | #188 | `152881063421680e117345f8b1ad4f5358f08e36` | TB-V09 | `tests/test_product_tb10_settlement_boundaries.py` |
| TB11 | #178 | #189 | `c831db95badc319fc30d3027d45717ebbea96fc7` | TB-V10 | `tests/test_product_tb11_audit.py` |
| TB12 | #190 | #193 | `63da6cd6eba29e70eaff8c3904e95684cb6c6e9d` | (structural audit hardening) | `tests/test_product_tb12_audit.py` |
| TB13 | #191 | #194 | `0aa4533eb2b007fc59e30c814571d4965b191017` | (execution/authority hardening) | `tests/test_product_tb13_audit.py` |
| TB14 | #192 | #195 | `e752d15663a6ebb4b58206f0178443c3d4ddfb9c` | (independent reconciliation) | `tests/test_product_tb14_reconciliation.py` |
| TB15 | #196 | (this PR) | (this PR squash) | (assertion-level evidence / 5 partial mappings) | `tests/test_product_tb15_evidence.py` |

Each PR merged only after exact-head CI green, an independent
SubQ Savant 1.4 Max APPROVE recorded in the PR body for the full
head SHA, guarded squash merge (`--match-head-commit`), and a
successful main-push CI run on the exact squash commit.

## The 33 previously open positions

Positions are one-based within their own matrix
(`docs/p12-rm13-coverage-matrix.md`): 8 from the original 40,
11 from the remediation 45, and 14 from AC01–AC12 (36 positions).
Each row links the prior reference in the TB chain, the owning
TB issue (the TB issue whose prior-acceptance list names the position), CI-discovered evidence, the expected observation, and
the residual limit. Synthetic success below is never counted as
real provider proof.

| Position | Prior ref | TB issue | Linked tests | Expected observation | Residual limit |
| --- | --- | --- | --- | --- | --- |
| ORIG-02 | #73 item 2 | #169 | `tests/test_product_trust_boundary_resolver_tb02.py; tests/test_trust_boundary_vectors.py` | Unavailable resolver yields durable unresolved, never a match | No real resolver/provider source |
| ORIG-10 | #76 item 1 | #172 | `tests/test_product_allowance_reservations.py; tests/test_product_allowance_cutoff.py` | Slot+budget reservations commit atomically bound to operation/actor grant/budget digest/allowance key/all windows; confirmed/outstanding/safe-remaining exact without double counting | Synthetic policies only; no live pool |
| ORIG-14 | #77 item 2 | #173 | `tests/test_product_resume_dispatch.py; tests/test_product_latch_origin.py` | Resume revalidates grants/policy/windows/stops/exposure/limits in-tx; stale replay cannot clear a newer latch | No live pool/policy source |
| ORIG-15 | #77 item 3 | #170 | `tests/test_product_internal_fanout.py; tests/test_product_fanout_capability.py` | Unbounded/opaque fan-out refused before sender; per-request cap enforced at the sender boundary | Synthetic adapter only |
| ORIG-16 | #77 item 4 | #171 | `tests/test_product_allowance_pauses.py; tests/test_product_allowance_cutoff.py` | Warning-only vs pause-on-threshold: below/equal/above, concurrent and restart cases exact; blocking reason surfaced without raw evidence | Synthetic policies only |
| ORIG-20 | #79 item 1 | #175 | `tests/test_product_tb08_source_contents.py; tests/test_product_reconciliation.py` | All seven kinds source/digest/identity checked; external kinds need captured rows | Real provider rows unavailable |
| ORIG-22 | #79 item 3 | #177 | `tests/test_product_tb10_settlement_boundaries.py; tests/test_product_settlement_recovery.py` | Exactly-once settlement, drift holds, exposure preserved | Synthetic billing rows only |
| ORIG-38 | #84 item 2 | #171 | `tests/test_product_negative_traces_ac12.py; tests/test_product_tb07_dispatch_release_races.py` | Seven traces deny/hold with exact sender counts after reopen | Synthetic traces only |
| REM-10 | #121 item 1 | #172 | `tests/test_product_capacity_windows.py; tests/test_product_allowance_window_attribution.py` | Per-window cutoff/provenance exact; ambiguous attribution holds | Synthetic observations only |
| REM-13 | #122 item 1 | #173 | `tests/test_product_final_dispatch.py; tests/test_product_resume_dispatch.py` | Resume bound to pool scope; stale replay cannot clear newer latch | No live owner pool |
| REM-15 | #122 item 3 | #174 | `tests/test_product_tb07_dispatch_release_races.py; tests/test_product_final_dispatch.py` | Both race orderings serialize to exactly one decision | In-process SQLite only |
| REM-16 | #123 item 1 | #170 | `tests/test_product_fanout_capability.py; tests/test_product_internal_fanout.py` | Version-bound send capability required; observer-only insufficient | Real transport unproven |
| REM-21 | #124 item 3 | #174 | `tests/test_product_tb07_dispatch_release_races.py; tests/test_product_no_start_recovery.py` | Exactly-once no-start release; competing releases settle once | Synthetic inspection only |
| REM-25 | #126 item 1 | #175 | `tests/test_product_tb08_source_contents.py; tests/test_product_reconciliation_provenance.py` | Seven-kind attribution/identity/scope/timing/digest fail closed | Real records unavailable |
| REM-28 | #127 item 1 | #176 | `tests/test_product_tb09_correction_replacement.py; tests/test_product_correction_proof.py` | Correction needs original digest + chain version + replacement row | Synthetic replacement rows only |
| REM-29 | #127 item 2 | #176 | `tests/test_product_tb09_correction_replacement.py; tests/test_product_reconciliation_corrections.py` | Effective chain revalidated; settled discrepancies hold, no double charge | Explicit disposition still required live |
| REM-31 | #105 item 1 | #177 | `tests/test_product_tb10_settlement_boundaries.py; tests/test_product_observed_settlement.py` | Observed consumption settles financials only; acceptance separate | Synthetic failed-work records |
| REM-32 | #105 item 2 | #177 | `tests/test_product_tb10_settlement_boundaries.py; tests/test_product_settlement_recovery.py` | Recovery at every write boundary, at most one posting | In-process faults only |
| REM-44 | #109 item 2 | #171 | `tests/test_product_negative_traces_ac12.py; tests/test_product_tb07_dispatch_release_races.py` | Seven traces with exact counts and reopen state | Synthetic traces only |
| AC01-1 | #143 item 1 | #170 | `tests/test_product_fanout_capability.py; tests/test_product_internal_fanout.py` | Controlled routes need protected send capability or bound | Live adapter transport unproven |
| AC01-3 | #143 item 3 | #170 | `tests/test_product_fanout_capability.py; tests/test_trust_boundary_vectors.py` | Positive controls preserved (opaque denial, trusted bounded/mediated adapters) and concurrent capacity claims / false caller estimates cannot relax the cap | Synthetic endpoint only |
| AC03-2 | #145 item 2 | #174 | `tests/test_product_no_start_recovery.py; tests/test_product_tb07_dispatch_release_races.py` | Interruption/race recovery retains uncertainty, no premature release | Synthetic markers only |
| AC04-1 | #146 item 1 | #172 | `tests/test_product_allowance_window_attribution.py; tests/test_product_capacity_windows.py` | Per-window identity/coverage/unit/usage/cutoff proof required | Synthetic observations only |
| AC06-1 | #148 item 1 | #173 | `tests/test_product_resume_dispatch.py; tests/test_product_latch_origin.py` | Resume revalidates authority/policy/window/exposure in-tx | No live policy source |
| AC06-2 | #148 item 2 | #174 | `tests/test_product_tb07_dispatch_release_races.py; tests/test_product_final_dispatch.py` | Resume vs dispatch serialized in both orders | In-process only |
| AC06-3 | #148 item 3 | #174 | `tests/test_product_tb07_dispatch_release_races.py; tests/test_product_resume_dispatch.py` | Crash/replay around decision preserves latch and balances | Synthetic crashes only |
| AC08-1 | #150 item 1 | #175 | `tests/test_product_tb08_source_contents.py; tests/test_product_reconciliation_provenance.py` | Authoritative source per kind enforced; external rows captured | Real sources unavailable |
| AC08-2 | #150 item 2 | #175 | `tests/test_product_tb08_source_contents.py; tests/test_product_reconciliation_ordering.py` | Source/digest/scope/attempt mutations fail closed per kind | Representative mutations |
| AC09-1 | #151 item 1 | #176 | `tests/test_product_tb09_correction_replacement.py; tests/test_product_correction_proof.py` | Registered proof + replacement row both required | Synthetic registry only |
| AC09-2 | #151 item 2 | #176 | `tests/test_product_tb09_correction_replacement.py; tests/test_product_reconciliation_corrections.py` | Amount 1 accepted, 7 rejected under identical digests | Synthetic replacement rows |
| AC10-1 | #152 item 1 | #177 | `tests/test_product_tb10_settlement_boundaries.py; tests/test_product_settlement_recovery.py` | Disposition bound to effective version; drift holds | In-process races only |
| AC10-2 | #152 item 2 | #177 | `tests/test_product_tb10_settlement_boundaries.py; tests/test_product_settlement_recovery.py` | Faults before/after selection, settle, publication recover once | Named fault points only |
| AC12-2 | #154 item 2 | #171 | `tests/test_product_negative_traces_ac12.py; tests/test_product_coverage_matrix_ac12.py` | Seven reopen traces + matrix audit automation green | Synthetic traces only |

## D1–D7 reassessment

Canonical D1–D7 live in `docs/evidence-rules.md` and
`docs/p12-rm13-coverage-matrix.md`. TB01–TB11 close the offline
product behavior for each divergence; none converts synthetic
evidence into live provider proof, so every verdict below remains
BLOCKED for a live trial.

| # | Reassessment after TB01–TB11 | Verdict |
| --- | --- | --- |
| D1 | Approved account/binding remains required offline; binding violations hold with zero sends (TB03) | BLOCKED (live account/authority external) |
| D2 | Resource/binding compatibility is cross-checked offline with denial reasons | BLOCKED (real provider compatibility external) |
| D3 | Adapter/profile consistency checked against catalog/binding offline | BLOCKED (live discovery external) |
| D4 | Missing/substituted identity holds acceptance; evidence preserved (TB03/TB08 joins) | BLOCKED (real adapter identity fields external) |
| D5 | Seven-record joins now verify external source contents (TB08), correction replacements (TB09), and settlement binding/recovery (TB10) offline | BLOCKED (real launch/billing records external) |
| D6 | Finite freshness bound + trusted-clock rechecks offline (TB07 launch-boundary races) | BLOCKED for live trial (live clock/ops external) |
| D7 | Freshness/availability observations required offline at admission/dispatch | BLOCKED for live trial (live capacity signals external) |

Additional owner-rehearsal dependency (not a D1–D7 id): the
limited-trial owner rehearsal remains unperformed; the synthetic
lifecycle and traces above are not a substitute.

## Residual limitations (honest)

- Synthetic evidence only: fake senders/endpoints, fake clocks,
  synthetic principals, local SQLite, mock ACP / real local CLIs
  where existing tests use them.
- Unsupported external capabilities stay held: real provider
  dispatch, real account/budget authorization, real capacity and
  identity/billing records, remote MCP/OAuth transport, real
  resolver rows (default resolver unavailable, fail-closed).
- Operator rehearsal unperformed: no owner-approved limited
  trial, no credential provisioning, no production rollout.
- #39 remains OPEN / BLOCKED / NO-GO. No live trial took place.
  Stop after merged-main CI for #178.
