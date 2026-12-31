#!/usr/bin/env bash
# Follow one CI run until PASSED (exit 0) or REAL FAILURE (exit 1). A job GitHub's Macs never
# picked up is not a failure: ci-retry.yml re-runs it, and when its retries (8) are used up this
# script re-runs the dropped job itself.
#   usage: watch_run.sh [--dry-run] RUN_ID
set -uo pipefail
. "$(dirname "$0")/lib.sh"
[ "${1:-}" = "--dry-run" ] && { DRY_RUN=1; shift; }
I=${1:-}
[[ "$I" =~ ^[0-9]+$ ]] || { echo "usage: watch_run.sh [--dry-run] RUN_ID" >&2; exit 2; }
idle=0; p=; errors=0
while :; do
  if ! s=$(gh api "$R/actions/runs/$I" --jq '[.status,(.conclusion//"-"),.run_attempt]|@tsv' 2>/dev/null); then
    errors=$((errors + 1))
    [ "$errors" -ge 15 ] && { echo "cannot read run $I (gh or network)" >&2; exit 2; }
    sleep "$POLL"; continue
  fi
  errors=0
  [ "$s" != "$p" ] && { echo "$(date -u +%T) $s"; p="$s"; idle=0; }
  case "$s" in
    completed*success*) echo PASSED; exit 0 ;;
    completed*)
      n=${s##*$'\t'}
      J=$(gh api "$R/actions/runs/$I/attempts/$n/jobs?per_page=50" \
            --jq '.jobs[]|select(.conclusion=="failure" or .conclusion=="cancelled")|.id')
      real=0
      for j in $J; do
        ann=$(gh api "$R/check-runs/$j/annotations" --jq '.[].message')
        grep -qE "not acquired by Runner|lost communication" <<<"$ann" || real=1
      done
      if [ -n "$J" ] && [ "$real" = 1 ]; then
        echo "REAL FAILURE jobs: $J"
        echo "read them: gh api $R/check-runs/JOB_ID/annotations"
        exit 1
      fi
      idle=$((idle + 1))
      if [ "$idle" -ge 22 ] || { [ "$n" -ge 8 ] && [ "$idle" -ge 5 ]; }; then
        echo "$(date -u +%T) re-running dropped job"
        write gh api -X POST "$R/actions/runs/$I/rerun-failed-jobs"
        [ "$DRY_RUN" = 1 ] && exit 0
        idle=0
      fi ;;
  esac
  sleep "$POLL"
done
