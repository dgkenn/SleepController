#!/usr/bin/env bash
# Send commit COMMIT to the bed's computer: a merge commit onto the deploy branch, which the box
# picks up within minutes. Then: deploy_watch.sh
#   usage: deploy_box.sh [--dry-run] [--expect SHA] [--fix "reason"] -m MESSAGE_FILE COMMIT
# Refuses unless ALL of:
#   - "Box on Windows" and "API contract" both succeeded on COMMIT
#   - the deploy branch is where this script left it, or --expect names its current head
#   - its head is a real merge whose tree is its second parent's, which COMMIT contains
#   - COMMIT is on the test branch
#   - a fresh health report (< 15 min) says nobody is in bed
#   - no feature freeze (ops/freeze.json) and COMMIT adds an ops/changes.json entry
#     (--fix "what is broken" is the way past these two only)
# Never forces.
set -euo pipefail
. "$(dirname "$0")/lib.sh"
usage() { echo 'usage: deploy_box.sh [--dry-run] [--expect SHA] [--fix "reason"] -m MESSAGE_FILE COMMIT' >&2; exit 2; }
expect=; fix=; fixing=0; msg=; C=
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --expect) expect=${2:-}; shift ;;
    --fix) fixing=1; fix=${2:-}; shift ;;
    -m | --message) msg=${2:-}; shift ;;
    -*) usage ;;
    *) [ -z "$C" ] || usage; C=$1 ;;
  esac
  shift
done
[ -n "$C" ] && [ -n "$msg" ] || usage
[ -s "$msg" ] || refuse "no commit message in $msg"
if [ "$fixing" = 1 ]; then
  [ -n "${fix// /}" ] || refuse '--fix needs a reason'
fi
msg=$(cd "$(dirname "$msg")" && pwd)/$(basename "$msg")
cd "$REPO_ROOT"
C=$(git rev-parse --verify -q "$C^{commit}") || refuse "no such commit"

OK=$(gh api "$R/actions/runs?head_sha=$C&per_page=30" \
  --jq '[.workflow_runs[]|select((.name=="Box on Windows" or .name=="API contract") and .conclusion=="success")|.name]|unique|length')
[ "$OK" = 2 ] || refuse "checks not both green ($OK/2). A commit outside their paths needs them dispatched:
  gh api -X POST $R/actions/workflows/box-windows.yml/dispatches -f ref=BRANCH
  gh api -X POST $R/actions/workflows/api-contract.yml/dispatches -f ref=BRANCH"

git fetch -q origin +health:refs/remotes/origin/health \
  "+$DEPLOY_BRANCH:refs/remotes/origin/$DEPLOY_BRANCH" \
  "+$TEST_BRANCH:refs/remotes/origin/$TEST_BRANCH"
D=$(git rev-parse "origin/$DEPLOY_BRANCH")
state=$(state_dir)/deploy_sha
left=$(cat "$state" 2>/dev/null || true)
if [ -n "$expect" ]; then
  [ "$(git rev-parse --verify -q "$expect^{commit}" || true)" = "$D" ] \
    || refuse "branches: the deploy branch is at $D, not --expect $expect"
else
  [ "$D" = "$left" ] || refuse "branches: the deploy branch is at $D, we left it at ${left:-<nothing recorded>}.
Look at what is there (git log -3 $D), then pass --expect $D"
fi
git rev-parse --verify -q "$D^2" >/dev/null || refuse "branches: the deploy head is not a merge commit"
git diff --quiet "$D" "$D^2" || refuse "branches: the deploy head has changes of its own"
git merge-base --is-ancestor "$D^2" "$C" || refuse "branches: $C does not contain what is deployed"
git merge-base --is-ancestor "$C" "origin/$TEST_BRANCH" || refuse "branches: $C is not on $TEST_BRANCH"

git show origin/health:latest.json | python3 -c '
import json, sys, datetime as T
d = json.load(sys.stdin)
age = (T.datetime.now(T.timezone.utc) - T.datetime.fromisoformat(d["generated_utc"])).total_seconds()
in_bed = d["wearable"]["used"]["in_session"]
print("in_session", in_bed, "report age_s", int(age))
sys.exit(0 if in_bed is False and age < 900 else 1)' || refuse "in bed, or a stale or unreadable health report"

if [ "$fixing" = 0 ]; then
  # frozen if today is inside the window here or in the US evening before (the box's zone)
  python3 - "$C" <<'PY' || refuse 'feature freeze (ops/freeze.json). Only fixes: --fix "what is broken"'
import json, subprocess, sys
from datetime import datetime, timedelta, timezone
texts = []
shown = subprocess.run(["git", "show", sys.argv[1] + ":ops/freeze.json"], capture_output=True, text=True)
if shown.returncode == 0:
    texts.append(shown.stdout)
try:
    with open("ops/freeze.json", encoding="utf-8") as fh:
        texts.append(fh.read())
except FileNotFoundError:
    pass
now = datetime.now(timezone.utc)
days = {now.date().isoformat(), (now - timedelta(hours=8)).date().isoformat()}
for text in texts:            # an unreadable freeze file refuses too
    f = json.loads(text)
    if any(f["from"] <= d <= f["to"] for d in days):
        sys.exit(1)
PY
  python3 - "$D" "$C" <<'PY' || refuse 'ops/changes.json has no new entry for this deploy. Add {"date", "text"} (or --fix "reason")'
import json, subprocess, sys
def entries(sha):
    p = subprocess.run(["git", "show", sha + ":ops/changes.json"], capture_output=True, text=True)
    rows = json.loads(p.stdout) if p.returncode == 0 else []
    return {(r["date"], r["text"]) for r in rows if r.get("date") and r.get("text")}
sys.exit(0 if entries(sys.argv[2]) - entries(sys.argv[1]) else 1)
PY
fi

body=$(cat "$msg")
[ "$fixing" = 1 ] && body="$body

Fix: $fix"
if [ "$DRY_RUN" = 1 ]; then
  echo "DRY RUN: every check passed. Would merge $C onto $DEPLOY_BRANCH (now $D) and push."
  exit 0
fi
M=$(printf '%s\n' "$body" | git commit-tree "$C^{tree}" -p "$D" -p "$C" -F -)
git push -q origin "$M:refs/heads/$DEPLOY_BRANCH" || refuse "push rejected (the branch moved?): nothing sent"
echo "$M" >"$state"
echo "SENT $M"
