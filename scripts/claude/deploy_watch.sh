#!/usr/bin/env bash
# Wait until the health report says the box runs COMMIT and its smoke test passed (exit 0).
#   usage: deploy_watch.sh [COMMIT]     (default: the last one deploy_box.sh sent)
set -uo pipefail
. "$(dirname "$0")/lib.sh"
sha=${1:-$(cat "$(state_dir)/deploy_sha" 2>/dev/null)}
[ -n "$sha" ] || { echo "usage: deploy_watch.sh COMMIT (nothing recorded)" >&2; exit 2; }
want=${sha:0:7}
cd "$REPO_ROOT" || exit 2
p=; end=$((SECONDS + ${WAIT_S:-3000}))
while [ "$SECONDS" -lt "$end" ]; do
  git fetch -q origin +health:refs/remotes/origin/health 2>/dev/null
  s=$(git show origin/health:latest.json | python3 -c '
import json, sys
d = json.load(sys.stdin)
w = (d.get("log_tails") or {}).get("watchdog") or []
w = "\n".join(w) if isinstance(w, list) else str(w)
i = w.rfind("SMOKE")
print(d["version"]["sha"], d["verdict"], w[i:i + 60].replace("\n", " ") if i >= 0 else "-", d.get("replay_gate"))')
  [ "$s" != "$p" ] && echo "$(date -u +%T) $s"
  p="$s"
  case "$s" in "$want"*"SMOKE PASS"* | "$want"*"SMOKE TEST PASS"*) echo LIVE; exit 0 ;; esac
  sleep "${POLL_DEPLOY:-45}"
done
echo "TIMEOUT: the box never reported $want with a passing smoke test (triage.py)"
exit 1
