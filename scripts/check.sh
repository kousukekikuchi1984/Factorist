#!/bin/sh
# Baseline checks for Factorist: the single entry point used by CI
# (.github/workflows/ci.yml) and available locally.
#
# Checks:
#   1. The design document exists and is not empty.
#   2. No whitespace errors in the diff (git diff --check).
#   3. No trailing whitespace in tracked or untracked (non-ignored) files.
#   4. The workspace manifest is valid and the offline unit tests pass
#      (scripts/validate_manifest.py plus tests/test_*.py, including the
#      fetch-preflight, docs, and integration-host unit tests). The
#      network fetch integration test and the real-CLI offline
#      integration scenario run as separate CI jobs
#      (tests/run_integration_fetch.py, tests/run_integration_clis.py).
#
# Usage:
#   ./scripts/check.sh [base-commit]
#
# With a base commit (CI passes the PR base / push "before" SHA), the
# whitespace check runs on "<base>..HEAD". Without one it runs on the
# local staged+unstaged diff against HEAD. An invalid or all-zero base
# falls back to the HEAD diff; check 3 always runs.
#
# Reproducible local examples:
#   Passing:
#     ./scripts/check.sh
#   Failing (trailing whitespace in a tracked file):
#     printf 'trailing space  \n' >> README.md
#     ./scripts/check.sh   # exits 1; then: git checkout -- README.md
#   Failing (missing design document):
#     mv docs/architecture.ja.md /tmp/
#     ./scripts/check.sh   # exits 1; then: mv /tmp/architecture.ja.md docs/
set -eu

cd "$(dirname "$0")/.."

fail=0

# 1. Design document must exist and be non-empty.
design_doc="docs/architecture.ja.md"
if [ ! -s "$design_doc" ]; then
  echo "error: design document is missing or empty: $design_doc" >&2
  fail=1
fi

# 2. Whitespace errors in the diff.
base="${1:-}"
if [ -n "$base" ] && git rev-parse --verify --quiet "$base^{commit}" >/dev/null 2>&1; then
  if ! git diff --check "$base" HEAD; then
    echo "error: whitespace errors in diff $base..HEAD (see above)" >&2
    fail=1
  fi
elif git rev-parse --verify --quiet HEAD >/dev/null 2>&1; then
  if ! git diff --check HEAD; then
    echo "error: whitespace errors in local diff against HEAD (see above)" >&2
    fail=1
  fi
fi

# 3. Trailing whitespace in tracked or untracked (non-ignored) files.
#    This keeps the check meaningful for already-committed files locally,
#    where a bare "git diff --check HEAD" would pass vacuously.
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT INT TERM
printf '0\n' >"$tmp"
git ls-files --cached --others --exclude-standard | while IFS= read -r file; do
  [ -f "$file" ] || continue
  if grep -I -q '[[:blank:]]$' "$file" 2>/dev/null; then
    echo "error: trailing whitespace: $file" >&2
    printf '1\n' >"$tmp"
  fi
done
if [ "$(cat "$tmp")" = "1" ]; then
  fail=1
fi
rm -f "$tmp"
trap - EXIT INT TERM

# 4. Workspace manifest validation and tests (standard library only).
if ! python3 scripts/validate_manifest.py workspace/manifest.json; then
  fail=1
fi
if ! python3 -m unittest discover -s tests; then
  fail=1
fi

if [ "$fail" -ne 0 ]; then
  exit 1
fi
echo "baseline checks passed"
