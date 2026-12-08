#!/usr/bin/env bash
# Crash-drill soak (docs/benchmarks/protocol.md, section 5): run the crash drill back to back
# with seeds 1, 2, ... on one throwaway Postgres cluster until the time is up.
# Usage: scripts/drill_soak.sh OUTDIR [HOURS]   (default 72; SOAK_S overrides it in seconds)
set -uo pipefail
export LC_ALL=C

OUT=${1:?usage: scripts/drill_soak.sh OUTDIR [HOURS]}
HOURS=${2:-72}
SOAK_S=${SOAK_S:-$((HOURS * 3600))}
RUN_LIMIT_S=${RUN_LIMIT_S:-1800}
MIN_LEFT_S=${MIN_LEFT_S:-900}
MAX_BAD_IN_A_ROW=3

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
mkdir -p "$OUT/runs"
OUT="$(cd "$OUT" && pwd)"
cd "$ROOT" || exit 1

note() { echo "$(date -u +%FT%TZ) $*" >> "$OUT/soak.log"; }
load1() { python3 -c 'import os; print(os.getloadavg()[0])'; }

DSN=$(scripts/pgtest.sh start) || {
  note "postgres did not start"
  exit 1
}
note "start sha=$(git rev-parse HEAD) soak_s=$SOAK_S run_limit_s=$RUN_LIMIT_S"
echo "seed,started_utc,elapsed_s,exit,load1,result" > "$OUT/runs.csv"

end=$(($(date +%s) + SOAK_S))
seed=1
bad=0
reason="time"
while [ $((end - $(date +%s))) -ge "$MIN_LEFT_S" ]; do
  json="$OUT/runs/drill-$seed.json"
  load=$(load1)
  started=$(date -u +%FT%TZ)
  t0=$(date +%s)
  timeout "$RUN_LIMIT_S" uv run sluice bench drill --dsn "$DSN" --seed "$seed" --out "$json" \
    > "$OUT/runs/drill-$seed.log" 2>&1
  rc=$?
  elapsed=$(($(date +%s) - t0))
  if [ -s "$json" ]; then
    if python3 -c 'import json, sys; r = json.load(open(sys.argv[1]))["results"]
sys.exit(1 if r["duplicate_commits"] else 0)' "$json"; then
      result=clean
    else
      result=duplicates
    fi
  elif [ "$rc" -eq 124 ]; then
    result=time_limit
  else
    result=no_result
  fi
  echo "$seed,$started,$elapsed,$rc,$load,$result" >> "$OUT/runs.csv"
  if [ "$result" = duplicates ]; then
    reason="duplicate commit at seed $seed"
    break
  fi
  if [ "$result" = clean ]; then bad=0; else bad=$((bad + 1)); fi
  if [ "$bad" -ge "$MAX_BAD_IN_A_ROW" ]; then
    reason="$bad runs in a row without a result, last seed $seed"
    break
  fi
  seed=$((seed + 1))
done

note "end reason=$reason runs=$(($(wc -l < "$OUT/runs.csv") - 1))"
if [ "$reason" = time ]; then
  scripts/pgtest.sh stop
  note "postgres stopped"
else
  note "postgres kept for debugging"
fi
touch "$OUT/done"
