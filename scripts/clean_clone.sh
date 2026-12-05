#!/usr/bin/env bash
# Clone the checkout into a fresh directory and run the README quickstart lines verbatim.
# Usage: scripts/clean_clone.sh [source-repo]   (default: this checkout)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="${1:-$ROOT}"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/sluice-clean-clone.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

git clone --quiet "$SRC" "$WORK/sluice"
cd "$WORK/sluice"

# The quickstart is the fenced block between the two markers in the clone's README.
awk '/<!-- quickstart:end -->/ {on=0} on && !/^```/ {print} /<!-- quickstart:start -->/ {on=1}' \
  README.md > "$WORK/quickstart.sh"

if ! [ -s "$WORK/quickstart.sh" ]; then
  echo "clean_clone: no quickstart lines found in README.md" >&2
  exit 1
fi

echo "clean_clone: running the README quickstart in a fresh clone"
cat "$WORK/quickstart.sh"
# The test run must not use a database or keys, whatever the caller's environment holds.
env -u SLUICE_TEST_DSN bash -euxo pipefail "$WORK/quickstart.sh"
echo "clean_clone: ok"
