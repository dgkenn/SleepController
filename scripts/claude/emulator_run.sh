#!/usr/bin/env bash
# Press every button on the simulators: dispatch the "iOS app" workflow on your branch and print
# the run's id (then: watch_run.sh ID). The workflow cancels an earlier run of the same branch,
# so this refuses to start over one unless it is a push build and you ask with --cancel-push.
#   usage: emulator_run.sh [--dry-run] [--cancel-push] [--quick] [--only Class/test,...] [--ref BRANCH]
set -euo pipefail
. "$(dirname "$0")/lib.sh"
usage() { echo "usage: emulator_run.sh [--dry-run] [--cancel-push] [--quick] [--only A,B] [--ref BRANCH]" >&2; exit 2; }
ref=; only=; set_=all; cancel=0
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --cancel-push) cancel=1 ;;
    --quick) set_=quick ;;
    --only) only=${2:-}; shift ;;
    --ref) ref=${2:-}; shift ;;
    *) usage ;;
  esac
  shift
done
mine=$(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD)
[ -n "$ref" ] || ref=$mine
busy=$(gh api "$R/actions/workflows/ios.yml/runs?branch=$ref&per_page=20" \
  --jq '.workflow_runs[]|select(.status!="completed")|"\(.id) \(.event)"')
while read -r id event; do
  [ -n "$id" ] || continue
  [ "$event" = push ] || refuse "run $id ($event) is still going on $ref; a new one would cancel it"
  [ "$cancel" = 1 ] || refuse "push run $id is still going on $ref; --cancel-push to cancel it"
  [ "$ref" != "$DEPLOY_BRANCH" ] || refuse "not cancelling a run of the deploy branch"
  [ "$ref" = "$mine" ] || refuse "not cancelling a run of $ref: you are on $mine"
  echo "cancelling push run $id" >&2
  write gh api -X POST "$R/actions/runs/$id/cancel" >&2
done <<<"$busy"
args=()
[ "$set_" = quick ] && args+=(-f "inputs[set]=quick")
[ -n "$only" ] && args+=(-f "inputs[only]=$only")
dispatch_and_find ios.yml "$ref" ${args[@]+"${args[@]}"}
