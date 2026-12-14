# Workspace manifest

`manifest.json` pins the exact revisions of the three component
repositories (Delegist, Allocist, Contextist) that Factorist verifies
together. It is plain JSON so it can be read without new dependencies;
`scripts/validate_manifest.py` (standard library only) checks it in CI
via the single entry point `scripts/check.sh`.

## Candidate vs. verified combinations

The top-level `combination.status` distinguishes the two states:

- `candidate` — an unverified combination recorded from the design
  report (section 2). No integration test has passed for it yet, and it
  must not carry `verification_evidence`.
- `verified` — a combination that passed the integration checks in this
  repository. It must carry a non-empty `verification_evidence` list
  referencing that evidence (for example CI run URLs or evidence files).

The current manifest is a `candidate`. Promoting it requires evidence
from the offline integration tests, not an edit to this file alone.

## Fields

Each component records: `name`, `source_url`, `object_format`
(`sha1` — 40 hex chars — or `sha256` — 64 hex chars), the full `commit`
object ID (mutable references such as branch names are rejected),
`contract_locations` (paths inside the component repository),
`required_capabilities` relied on by Factorist, optional
`optional_capabilities`, `tool_versions`, and `specification_links`.

Specification links point at the pinned revision in the component
repository. Factorist links to component specifications instead of
copying them, so the component repositories remain the source of truth
for their contracts.

## Validation

```sh
python3 scripts/validate_manifest.py workspace/manifest.json
python3 -m unittest discover -s tests
./scripts/check.sh   # runs both, plus the baseline checks
```

The tests reject incorrect SHA-1/SHA-256 lengths, non-hex or uppercase
object IDs, duplicates, missing required fields, and mutable branch
references.

## Compatibility registry (promotion vs. tracking)

`manifest.json` tracks candidate pins. `compatibility.json` records
tested configurations separately, so moving a tracking pin never
promotes it by itself:

- The `baseline_id` configuration is the recommended combination. It
  must carry verification evidence, and it changes only when a
  maintainer updates its commits together with fresh evidence from
  the compatibility CI job. A failing candidate configuration is
  evaluated without modifying either file, so the baseline stays
  intact.
- Each configuration records full component commits, an expected
  outcome (`compatible` or `incompatible`), and a probe scope.
  Configurations that were not probed (`tested: false`) are reported
  as untested and are never counted as passing.
- `delegist-alpha.2` is recorded explicitly: tag object `410b5204…`
  peeling to commit `48c74a6b…`, distinct from the investigated
  commit `fafc9aab…` in the manifest. The alpha.2 binary has no
  `models` CLI and no `run --model` selection, so a model-required
  configuration must be detected incompatible and must not launch.

The runner (`tests/run_compatibility.py`, CI job "Compatibility and
contract regression") fetches each configuration's exact commits,
builds the real binaries, and probes the contracts defined in
`tests/fixtures/contract-expectations.json` (required fields, known
outcome/status values, CLI capabilities). Before probing, it feeds
deliberate mutations (removed required field, unknown status,
missing capability) through the detector and fails if any go
undetected. Its results document records, per configuration: full
component commits, contract-file digests, the Allocist fixture
digest, the Factorist verifier commit and tree state, Python/Rust
versions and platform, the probe scope actually executed, actual
Delegist launch counts from the mock launch log, findings, and the
outcome. CI uploads it as the `compatibility-results` artifact.
Ad-hoc single-component or coordinated candidates can be evaluated
without editing the registry (no alternate candidate revisions are
recorded yet; `--override-expect` exists for expected-incompatible
candidates such as older versions):

```sh
python3 tests/run_compatibility.py --override Allocist=<full-commit>
python3 tests/run_compatibility.py --override Delegist=<full-commit> --override-expect incompatible
```

## Fetching a task workspace

`scripts/fetch_workspace.py` fetches the requested components (all by
default) from their allowlisted source URLs into an isolated task
workspace:

```sh
python3 scripts/fetch_workspace.py /path/to/empty-task-workspace
python3 scripts/fetch_workspace.py /path/to/ws --component Allocist
# layout: <dest>/sources/<Component>/ checked out detached at the pinned commit
```

The destination must not exist or must be empty; an existing checkout or
untracked files there are never modified. Each fetched component is
verified (HEAD equals the pinned commit, object format — including
Delegist's SHA-256 — matches, working tree clean) before the next one
is fetched. Fetching runs in its own CI job
(`tests/run_integration_fetch.py`), which also verifies that
uncommitted changes made in one workspace never appear in a fresh one.
