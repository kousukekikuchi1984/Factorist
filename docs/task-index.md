# Task index

Each step is one issue, implemented in order, one pull request at a
time. The linked issue is the source of truth for scope and status;
this index only points at entry points. Steps whose entry points say
"defined by the issue" have no implementation yet.

| Step | Issue | Focus | Entry points |
| --- | --- | --- | --- |
| F01 | [#2](https://github.com/kousukekikuchi1984/Factorist/issues/2) | Baseline CI on every pull request | `.github/workflows/ci.yml`, `scripts/check.sh` |
| F02 | [#3](https://github.com/kousukekikuchi1984/Factorist/issues/3) | Pin the three component revisions | `workspace/manifest.json`, `workspace/README.md`, `scripts/validate_manifest.py`, `tests/test_manifest.py` |
| F03 | [#4](https://github.com/kousukekikuchi1984/Factorist/issues/4) | Fetch pinned revisions into isolated workspaces | `scripts/fetch_workspace.py`, `tests/test_fetch_workspace.py`, `tests/run_integration_fetch.py` |
| F04 | [#5](https://github.com/kousukekikuchi1984/Factorist/issues/5) | Workspace entry points for developers and agents | `AGENTS.md`, this index, `tests/test_docs.py` |
| F05 | [#6](https://github.com/kousukekikuchi1984/Factorist/issues/6) | Offline integration with the three real CLIs | `tests/integration_host.py`, `tests/run_integration_clis.py`, `tests/fixtures/allocist-selected.input.json`, `tests/test_integration_host.py` |
| F06 | [#7](https://github.com/kousukekikuchi1984/Factorist/issues/7) | Block launches on capacity/policy failure | `tests/integration_host.py`, `tests/run_integration_blocked.py`, `tests/test_blocked_host.py` |
| F07 | [#8](https://github.com/kousukekikuchi1984/Factorist/issues/8) | Independent acceptance vs. execution status | `tests/integration_host.py`, `tests/run_integration_acceptance.py`, `tests/test_acceptance_host.py` |
| F08 | [#9](https://github.com/kousukekikuchi1984/Factorist/issues/9) | Recovery from lost receipts / interruption | `tests/integration_host.py`, `tests/run_integration_recovery.py`, `tests/test_recovery_host.py` |
| F09 | [#10](https://github.com/kousukekikuchi1984/Factorist/issues/10) | Resume from Contextist after handoff | `tests/integration_host.py`, `tests/run_integration_handoff.py`, `tests/test_handoff_host.py` |
| F10 | [#11](https://github.com/kousukekikuchi1984/Factorist/issues/11) | Duplicate requests and last-slot contention | `tests/contention_host.py`, `tests/run_integration_contention.py`, `tests/test_contention_host.py` |
| F11 | [#12](https://github.com/kousukekikuchi1984/Factorist/issues/12) | Compatibility and contract regression detection in CI | `workspace/compatibility.json`, `tests/compatibility_host.py`, `tests/run_compatibility.py`, `tests/test_compatibility_host.py`, `tests/fixtures/contract-expectations.json` |
| F12 | [#13](https://github.com/kousukekikuchi1984/Factorist/issues/13) | Limited-trial readiness and recovery procedures | `docs/limited-trial-runbook.md`, `docs/trial-decision-record.md`, `tests/test_docs.py` |

Start with `AGENTS.md` for reading order, write boundaries, fetching,
and per-client checks. The design rationale is in
`docs/architecture.ja.md`.
