#!/usr/bin/env bash
# Start a TestFlight upload (ios-testflight.yml) of a pushed branch and print the run's id.
# Read ios/CLAUDE.md's release gate first. Then: testflight_watch.sh RUN_ID
#   usage: testflight.sh [--dry-run] [--ref BRANCH]     (default: the branch checked out)
set -euo pipefail
. "$(dirname "$0")/lib.sh"
ref=
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --ref) ref=${2:-}; shift ;;
    *) echo "usage: testflight.sh [--dry-run] [--ref BRANCH]" >&2; exit 2 ;;
  esac
  shift
done
[ -n "$ref" ] || ref=$(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD)
sha=$(gh api "$R/commits/$ref" --jq .sha) || refuse "branch '$ref' is not on GitHub"
echo "TestFlight upload of $ref at ${sha:0:8}" >&2
dispatch_and_find ios-testflight.yml "$ref"
