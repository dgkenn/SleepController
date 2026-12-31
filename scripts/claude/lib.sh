# shellcheck shell=bash
# Shared by the scripts in this folder: repository, state folder, dry run. Source it, don't run it.
# shellcheck disable=SC2034  # used by the scripts that source this
REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
R=repos/${SLEEPCTL_REPO:-dgkenn/SleepController}
DEPLOY_BRANCH=claude/confident-gates-rg7af0
TEST_BRANCH=claude/glitch-test
DRY_RUN=${DRY_RUN:-0}
POLL=${POLL:-60}

# state that must outlive a session: inside .git (never committed), shared by all worktrees
state_dir() {
  local d
  d=$(git -C "$REPO_ROOT" rev-parse --git-common-dir)
  case "$d" in /*) ;; *) d="$REPO_ROOT/$d" ;; esac
  mkdir -p "$d/claude-ops" && echo "$d/claude-ops"
}

# everything that writes to GitHub goes through this
write() {
  if [ "$DRY_RUN" = 1 ]; then echo "DRY RUN, not done: $*"; return 0; fi
  "$@"
}

refuse() { echo "REFUSED: $*" >&2; exit 1; }

# id of the newest workflow_dispatch run of workflow $1 on branch $2 (empty if none)
latest_dispatch() {
  gh api "$R/actions/workflows/$1/runs?event=workflow_dispatch&branch=$2&per_page=1" \
    --jq '.workflow_runs[0].id // empty'
}

# dispatch workflow $1 on branch $2 (further args go to gh api), then print the new run's id
dispatch_and_find() {
  local wf=$1 ref=$2 before id i
  shift 2
  if [ "$DRY_RUN" = 1 ]; then
    write gh api -X POST "$R/actions/workflows/$wf/dispatches" -f ref="$ref" "$@"
    return 0
  fi
  before=$(latest_dispatch "$wf" "$ref")
  gh api -X POST "$R/actions/workflows/$wf/dispatches" -f ref="$ref" "$@" >/dev/null || return 1
  for i in $(seq 1 12); do
    sleep 5
    id=$(latest_dispatch "$wf" "$ref")
    if [ -n "$id" ] && [ "$id" != "$before" ]; then echo "$id"; return 0; fi
  done
  echo "dispatched $wf, but its run has not appeared after $((i * 5)) s" >&2
  return 1
}
