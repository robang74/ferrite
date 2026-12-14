#!/usr/bin/env bash
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
REL="$(uname -r | tr '[:upper:]' '[:lower:]')"
if [[ "$REL" == *ferrite* ]]; then
  DEFAULT_LABEL="ferrite-baremetal"
else
  DEFAULT_LABEL="baseline-linux"
fi
LABEL="${1:-$DEFAULT_LABEL}"
shift || true

python3 "$DIR/gauntlet.py" --label "$LABEL" "$@"

if [[ "$LABEL" != "baseline-linux" && -f "$DIR/results/baseline-linux.json" ]]; then
  echo ""
  python3 "$DIR/gauntlet.py" --compare "$DIR/results/baseline-linux.json" "$DIR/results/${LABEL}.json" \
    | tee "$DIR/results/compare-linux-vs-${LABEL}.md"
fi
