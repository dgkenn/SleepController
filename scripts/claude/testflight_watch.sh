#!/usr/bin/env bash
# Follow a TestFlight upload, then ask App Store Connect (asc-status.yml) until the build is in
# testing. Build number = the upload run's number followed by 0.
#   usage: testflight_watch.sh [--dry-run] [--ref BRANCH] UPLOAD_RUN_ID
set -uo pipefail
. "$(dirname "$0")/lib.sh"
ref=$TEST_BRANCH; I0=
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --ref) ref=${2:-}; shift ;;
    *) I0=$1 ;;
  esac
  shift
done
[[ "$I0" =~ ^[0-9]+$ ]] || { echo "usage: testflight_watch.sh [--dry-run] [--ref BRANCH] UPLOAD_RUN_ID" >&2; exit 2; }
N=$(gh api "$R/actions/runs/$I0" --jq .run_number)0 || exit 2
bash "$(dirname "$0")/watch_run.sh" "$I0" || { echo "UPLOAD FAILED (build $N)"; exit 1; }
if [ "$DRY_RUN" = 1 ]; then
  write gh api -X POST "$R/actions/workflows/asc-status.yml/dispatches" -f ref="$ref"
  exit 0
fi
for _ in $(seq 1 12); do
  I=$(dispatch_and_find asc-status.yml "$ref") || { sleep "$POLL"; continue; }
  bash "$(dirname "$0")/watch_run.sh" "$I" >/dev/null || true
  L=$(for j in $(gh api "$R/actions/runs/$I/jobs" --jq '.jobs[].id'); do gh api "$R/actions/jobs/$j/logs"; done)
  if grep -aq "build $N.*IN_BETA_TESTING" <<<"$L"; then
    grep -a "build $N" <<<"$L" | cut -c30-200 | head -2
    echo "ON TESTFLIGHT $N"
    exit 0
  fi
  sleep "$POLL"
done
echo "NOT SHOWING YET $N"
exit 1
