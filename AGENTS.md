# Factorist workspace instructions

This file is the common entry point for people and agents working in the
Factorist repository. Factorist is the integration and verification
workspace for Delegist, Allocist, and Contextist. It adds no resident
orchestrator and no agent runtime of its own; the components stay
independently developed, built, and released.

## Read first, in this order

1. This file.
2. `README.md` for the project overview.
3. `docs/architecture.ja.md` for the design rationale.
4. `workspace/README.md` and `workspace/manifest.json` for the pinned
   component revisions and the candidate/verified distinction.
5. For component work, the contract at the pinned revision (linked from
   the manifest's `specification_links`) before any component code.

Do not assume instructions or code are inherited from sibling
directories. A neighbouring checkout (for example `../Delegist`) may be
at a different revision or dirty; read the component from the pinned
fetch instead (see below). If instructions conflict, stop and return
the conflict to the maintainer rather than widening permissions.

## Finding the task

`docs/task-index.md` maps each step (F01–F12) to its issue and entry
points. Work on one issue at a time, in order.

## Fetching components

```sh
# all three components
python3 scripts/fetch_workspace.py /path/to/empty-task-workspace

# one component, or several by repeating --component
python3 scripts/fetch_workspace.py /path/to/ws --component Allocist
python3 scripts/fetch_workspace.py /path/to/ws --component Delegist --component Contextist
```

This creates `<dest>/sources/<Component>/` at the pinned commit and
verifies HEAD, Git object format (Delegist is SHA-256), and a clean
tree. The destination must be absent or empty; existing checkouts and
untracked files are never modified. See `workspace/README.md`.

## Write boundaries

- The Factorist repository itself is writable for Factorist issues.
- Fetched copies under `<dest>/sources/` are read-only verification
  copies. Component changes belong in the component repositories'
  own issues and PRs, never as edits inside a fetched copy that are
  then committed to Factorist.
- Keep build output, caches, databases, reports, credentials, and
  personal settings outside the repository. Reference evidence by
  digest, link, and retention terms; do not commit secrets, raw logs,
  prompts, or report bodies.
- Integration checks run offline (fetching pinned sources and GitHub
  operations excepted). No provider sends, billing, real credentials,
  tags, releases, or deploys in this workspace.

## Worktrees vs. separate clones

| Situation | Use | Why |
| --- | --- | --- |
| Same trust boundary, per-product or per-assignee parallelism | Separate branch + `git worktree` from the fixed commit | Cheap isolation of uncommitted changes; refs and config partly shared |
| Mutually distrusting assignees, or long-lived parallel work | Separate clone in its own isolated environment | No shared refs/config; separate HOME, caches, and credentials |

In both cases start from the pinned commit, never copy uncommitted
changes from another checkout, and verify with `git rev-parse HEAD`
and `git status` before and after.

## Checks

```sh
./scripts/check.sh                                  # baseline + manifest + unit tests
python3 -m unittest discover -s tests               # offline tests only
python3 tests/run_integration_fetch.py              # network: fetch integration (CI job)
python3 tests/run_integration_clis.py               # builds the three CLIs, offline scenario with mock ACP (CI job)
python3 tests/run_integration_blocked.py            # blocked-launch scenarios: zero launches when unmet (CI job)
python3 tests/run_integration_acceptance.py         # independent acceptance: completed receipt is not acceptance (CI job)
python3 tests/run_integration_recovery.py           # safe recovery: lost/malformed/contradictory receipts, interruptions (CI job)
python3 tests/run_integration_handoff.py            # agent handoff: B resumes from Contextist, no chat transfer (CI job)
python3 tests/run_integration_contention.py         # duplicate requests and last-slot contention, actual launch counts (CI job)
python3 tests/run_compatibility.py                  # compatibility matrix + contract regression probes (CI job, uploads results)
```

CI (`.github/workflows/ci.yml`) runs the baseline checks and the fetch
integration job on every pull request and on pushes to `main`.

## Client entry-point checks

Perform these checks in whichever client you use. **None of the
client-specific behaviours below have been verified with the real
clients in this repository yet**; every row is `unverified` until
someone runs it and records the result. The generic smoke check for
all clients: fetch a workspace, confirm `HEAD` matches the manifest
for each fetched component, confirm only the intended root is
writable, and confirm `git status` is clean in the other roots.

| Client | Entry behaviour to check | Status |
| --- | --- | --- |
| Codex Local | Open the task parent; confirm each writable root individually | unverified |
| Codex Cloud | Confirm the preparation step may fetch only the pinned revisions; verify object format, tool versions, executable bits, and HEAD after any cache restore. If fetching is unavailable, limit work to a single repository and hand integration verification to CI | unverified |
| Cursor | Parent or multi-root opening; confirm the target root is writable and neighbours are not | unverified |
| Claude Code | Start at the target root; pass this file and `docs/task-index.md` explicitly instead of assuming sibling inheritance | unverified |
| OpenCode | Start at the target root (or the task parent); pass this file and `docs/task-index.md` explicitly instead of assuming sibling inheritance | unverified |

## Delivery rules

One issue, one topic, one pull request to `main`, with title and
description in English. Merge only after all checks pass on the latest
head commit; then verify CI on the merged commit on `main` before
starting the next issue.
