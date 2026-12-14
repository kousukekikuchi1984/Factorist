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
