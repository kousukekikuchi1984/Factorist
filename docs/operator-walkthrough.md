# Operator walkthrough: isolation, shutdown and recovery (synthetic rehearsal)

Basis: managing revision `42f08d12fa1093d1ac40ce7894c64fda3731c285`
(P12-C merged). This walkthrough prepares the designated operator
to run the runbook's shutdown/recovery procedure. It is rehearsed
here **only** with disposable local state, mock ACP, and synthetic
identifiers (`os:*` principals, `demo/m` selector, fake grants).

**Operator attestation status: PENDING.** Automated runners and
unit tests exist, pass, and are evidence that the *procedure*
works; they are not the designated operator's rehearsal. The
runbook gate item "Shutdown/recovery walkthrough rehearsed with
synthetic data by the operator who will run the trial" stays
**unchecked** until the named operator actually performs the steps
in §4 and signs §7 outside Git. No real credential is issued,
revoked, or tested at any point in this rehearsal.

## 1. Layout separation

| Zone | Contents | Write access | Rehearsal location (synthetic) |
| --- | --- | --- | --- |
| Controller checkout | Managing Factorist tree; operator issues commands from here | Operator only; trial artifacts never written here | This repository (read-mostly during rehearsal) |
| Pinned read-only sources | Delegist/Allocist/Contextist at manifest revisions | **Read-only**; verify HEAD + clean tree, never edit | `<fetch-dest>/sources/<Component>/` (`scripts/fetch_workspace.py`) |
| Disposable worker copy | Per-attempt isolated copy of the target; adapter copied into `bin/` | Worker process only, via Delegist | `<workspaces>/<attempt>/worker/` under a temp root |
| Protected verifier | Factorist oracle + acceptance service; separate principal from launcher | Reads frozen worker tree; writes verdicts to the store | In-process service, subprocess children with minimal env |
| Evidence location | Store DB, digests, receipts, gate reports | Operator/controller | Temp root in runners; **outside this repository** in any deployment |
| Credentials | Trial credentials (live only) | Custodian-issued, outside Git | **None exist in rehearsal** — mapping-file grants are synthetic stand-ins |

Allowed patch scope is enforced twice: the plan's
`allowed_paths` (e.g. only `scripts/validate_manifest.py` for the
proposed trial) bounds the worker, and unauthorized changes hold
the attempt (`unauthorized_paths`). Original trees stay clean:
the product verifies the target is clean inside `execute` —
after admission, before the attempt is prepared/dispatched
(`execution.py` target checks) — and the P06 runner additionally
asserts the pinned copy's `git status` is empty after execution
(`tests/run_product_p06.py`).

## 2. Which controls are real and which are simulated

| Control | Real in rehearsal | Simulated / absent |
| --- | --- | --- |
| Delegist/Allocist/Contextist binaries | Real pinned CLIs in the P05–P11 runners (not every runner uses all three) | Unit-test scenarios (S6/S10/S12/S13) use `FakeAllocist`/`FakeDelegist` or the in-memory `SlotLedger` stand-ins |
| Copy-based worker isolation, snapshot/digest, quarantine on reconcile | Real | OS-enforced write boundary (same OS user throughout) |
| Oracle subprocess separation (minimal env `PATH` only) | Real process split | Different OS user / filesystem permissions |
| Pause gate, single-slot admission, duplicate rejection | Real | — |
| Held slot across restart; time never releases it | Real | — |
| Reasoning participant | — | Scripted in-process participant |
| Coding agent | — | Mock ACP peer (cooperative synthetic patches) |
| Principals | Mapping resolution logic real | Authenticated sessions (mapping file is a stand-in; runners write it without permission restriction) |
| Credential revocation | — | Simulated by grant revocation (`revoked: true` / expired grant); no real credential exists |
| Billing lines | — | Absent; `charge` is `unsupported` from worker reports (see evidence rules) |
| Network egress denial | — | Not denied; subprocesses inherit host network |
| Backup/restore | Real store/Contextist copies | Operator-run restore in a live environment |

## 3. Preflight checks (no live provider, before any scenario)

"Offline" here means no provider contact or charges; the runners
still fetch the pinned component sources and build the real CLIs,
so the fetch step needs network access to GitHub.

```sh
python3 scripts/fetch_workspace.py /path/to/empty-ws   # pinned sources
git -C /path/to/empty-ws/sources/Delegist rev-parse HEAD  # = manifest pin (sha256 repo)
./scripts/check.sh                                      # baseline + unit suite
python3 tests/run_product_p05.py                        # routing/admission (real Allocist)
python3 tests/run_product_p06.py                        # isolated attempt; pinned copy stays clean
python3 tests/run_product_p07.py                        # stop & reconcile (real CLIs)
python3 tests/run_product_p08.py                        # verification & acceptance
python3 tests/run_product_p11.py                        # full rehearsal + gate report
```

Expected: all PASS; P11 gate report shows simulated evidence with
`live_agent_feasibility`/`economic_benefit`/`usability` untested.

## 4. Scenario walkthrough

Each scenario names its offline evidence and the observable that
must hold. Launch counts are always read from the mock peer's
outside-the-ledger launch log (or, live, provider-side records),
never from ledger counters alone. **Zero blind retries** is the
invariant in every scenario.

| # | Scenario | Evidence (runner / test) | Expected observable |
| --- | --- | --- | --- |
| S1 | Normal shutdown | P11 restart; `test_normal_shutdown_pause_blocks_admission_after_reconcile` | Completed attempt reconciled; pause blocks new admission; launches unchanged; after restart, dashboard dimensions/head sequence and the trace's acceptance id are identical |
| S2 | Interruption around dispatch (stall/kill) | P11 interrupted-attempt; F08 recovery (`tests/run_integration_recovery.py`) | Held `unknown_outcome` across restart; launches=1; retries=0; no relaunch on restart |
| S3 | Missing/lost receipt | P07 killed-attempt; `test_product_reconcile` unknown-receipt flow | Held; stop → confirm containment → inspect → reconcile preserves original outcome; slot freed only then |
| S4 | Residual changes | P07 quarantine; `test_quarantine_moves_residuals` | Residual moved to `quarantine/`; worker tree clean of it; original preserved for inspection |
| S5 | Duplicate submission | `test_replay_does_not_relaunch`; F10 contention | Replay returns original attempt; launches stay 1; new command for same work rejected as duplicate |
| S6 | Held slot + elapsed time | `test_held_slot_not_released_by_time_or_restart`; `test_elapsed_time_does_not_release_interrupted_slot` | Later-time and post-restart admissions still `slot_conflict`; only reconciliation frees the slot |
| S7 | Restart | P11 restart scenario; P11 interrupted-attempt scenario | Completed attempt's dashboard dimensions/head sequence and trace acceptance id identical after reopen; a held attempt likewise stays held across restart (interrupted scenario) |
| S8 | Backup restoration | P11 backup/restore | Attempt digest identical; Contextist head equal and the acceptance observation present after restore (not a full-observation equality proof) |
| S9 | Handoff without chat | P11 replacement; F09 (`tests/run_integration_handoff.py`) | New principal answers from records only; launches stay 1; no chat transferred |
| S10 | Budget mismatch stop | `test_budget_mismatch_denied_before_routing` | Mismatched budget denied before any Allocist call (calls=0); live cap/alert enforcement itself is operator procedure (evidence rules) |
| S11 | Simulated revocation | `test_revoked_grant_zero_admissions_and_no_allocist_call`; P11 stale-policy | Revoked/expired grant admits nothing, Allocist calls=0, launches unchanged. **Simulation only** — no real credential touched |
| S12 | Containment | `test_alive_descendant_blocks_reconcile` | Live descendant blocks reconciliation; slot stays held |
| S13 | Evidence expiry | `test_stale_facts_denied`, `test_expired_grant_zero_admissions` | Stale facts / expired grant admit nothing |
| S14 | Cleanup | P07 quarantine + P11 scenarios | Quarantined residuals retained under attempt root for inspection; temp evidence roots are disposable; nothing written to controller/pinned trees |

## 5. The seven reconciliation records (synthetic rehearsal)

After every attempt, match these one-to-one; any unmatched item
stays on hold and stops further dispatch.

| # | Record | Synthetic source in rehearsal | Product key/digest |
| --- | --- | --- | --- |
| 1 | Allocist input + decision | Fixture `allocist-selected.input.json` + fake/real Allocist output | `snapshot_digest`, `decision_digest`, `catalog_revision` on the evaluation/admission |
| 2 | Admission + reservation | `AdmissionService.admit` | `admission_id` and intent; the slot is claimed by that `admission_id` |
| 3 | Outside-host launch evidence | Mock peer launch log (outside the ledger) | Counted independently: exactly one launch for an attempt that crossed dispatch, zero for a verified never-started attempt (`test_reconciliation_record_keys_present_on_worker_observation` asserts the linkage keys) |
| 4 | Delegist receipt + report | FakeDelegist receipt/report (real Delegist in P05–P11 runners) | `receipt_digest`, `report_ref`/`report_digest`, exit mapping |
| 5 | Independent verdict | Oracle subprocesses on the frozen worker tree | Verdict record separate from execution status (P08) |
| 6 | Contextist record | Real Contextist binary, disposable DB | Evidence reference + observation + checkpoint at recorded revision (P08/P11 sync) |
| 7 | Billing line | **Synthetic only**: worker observation route block (`requested/selected/effective_model`, `provider`, `account`) with `charge: unsupported` | Live: provider billing line matched by the operator outside Git (evidence-rules D5) |

## 6. Shutdown sequence (operator checklist, synthetic)

1. Freeze: set the pause gate (operator path
   `OperationsService.pause`, which requires the `set_pause`
   grant; the unit test drives the same store gate via
   `AdmissionService.set_pause`); confirm new admissions are
   denied `paused` and launches are unchanged (S1).
2. Drain or hold: in-flight attempts reach a recorded terminal
   state or stay explicitly held (S2/S6); never relaunch blindly.
3. Reconcile: match the seven records (§5); unmatched items keep
   their holds and owners.
4. Checkpoint: write the final Contextist checkpoint; archive
   digests to the evidence location outside Git.
5. Revoke: **simulated here** by grant revocation (S11); live
   revocation is the credential custodian's procedure, attested
   separately.
6. Clean up: quarantine retained for inspection; disposable
   worker/temp roots removed per retention terms; controller and
   pinned trees verified clean (`git status` empty).

## 7. Operator attestation (NOT completed)

To be filled by the designated operator after personally running
§3–§6 with synthetic data. Until then this rehearsal remains
**pending** and the runbook gate stays unchecked.

| Field | Value |
| --- | --- |
| Operator (role label; identity kept outside Git) | `<pending>` |
| Date performed | `<pending>` |
| Scenarios performed (S1–S14) | `<pending>` |
| Exceptions / unmatched items | `<pending>` |
| Attestation statement | "I performed this walkthrough with synthetic data only; no live credential, endpoint, or charge was involved." — **not yet attested** |

## 8. Offline validation procedure

1. `python3 -m unittest tests.test_product_reconcile tests.test_product_measurements tests.test_product_admission tests.test_product_execution tests.test_docs`
2. `python3 tests/run_product_p07.py && python3 tests/run_product_p08.py && python3 tests/run_product_p11.py`
3. `python3 tests/run_integration_recovery.py` and `python3 tests/run_integration_handoff.py` (CI jobs; need the pinned CLIs built)
4. `./scripts/check.sh`
