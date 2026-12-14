#!/usr/bin/env bash
# SleepController on a Linux server: Oracle Always Free (Ampere ARM) or any Ubuntu 24.04 VM.
#
# Idempotent; run as root (cloud-init runs it at first boot, see cloud-init.yaml):
#   curl -fsSL https://raw.githubusercontent.com/dgkenn/SleepController/<branch>/deploy/cloud/install.sh | sudo bash
#
# Lays the box out exactly like the Windows PC (one checkout, .run/ beside it, deploy/.env,
# sleepctl.db), so the API, the daemon, diagnostics and the health snapshot need no changes:
#   /home/sleepctl/SleepController          the deploy target (never edited by hand)
#   /home/sleepctl/SleepController/.run     state, logs, heartbeats (git-ignored)
#   /home/sleepctl/SleepController/deploy/.env   secrets (0600, never committed)
# Services (systemd): sleepctl-api (127.0.0.1:8000), sleepctl-web (127.0.0.1:3000),
# sleepctl-daemon (only once data has been imported: .run/imported), and a 1-minute
# supervisor timer (self-update with smoke test + rollback, wedge restarts, backups, health
# publishing, Tailscale Funnel, Oracle idle watch). Nothing listens on a public port: HTTPS
# comes in through Tailscale Funnel, an outbound connection.
set -euo pipefail

BRANCH="${SLEEPCTL_BRANCH:-claude/confident-gates-rg7af0}"
REPO="${SLEEPCTL_REPO:-https://github.com/dgkenn/SleepController.git}"
SVC=sleepctl
HOME_DIR=/home/$SVC
ROOT=$HOME_DIR/SleepController
NO_SYSTEMD="${SLEEPCTL_NO_SYSTEMD:-0}"     # tests: install everything but the units
LOG=/var/log/sleepctl-install.log
exec > >(tee -a "$LOG") 2>&1

step() { echo; echo "==> $(date '+%F %T')  $*"; }
# HOME set explicitly: runuser keeps the caller's (root's) HOME, and npm / pip then try to
# write their caches under /root and fail.
as_svc() { runuser -u "$SVC" -- env HOME="$HOME_DIR" npm_config_cache="$HOME_DIR/.npm" "$@"; }

[ "$(id -u)" = 0 ] || { echo "run as root (sudo)"; exit 1; }
export DEBIAN_FRONTEND=noninteractive

step "packages"
apt-get update -q
apt-get install -y -q --no-install-recommends \
  python3 python3-venv python3-dev build-essential git sqlite3 curl ca-certificates jq age \
  nodejs npm rsync
node_ok() { node -e 'const [a,b]=process.versions.node.split(".").map(Number);process.exit(a>18||(a===18&&b>=17)?0:1)'; }
if ! node_ok; then
  step "node $(node --version) is too old for the dashboard: installing Node 20 (NodeSource)"
  curl -fsSL https://deb.nodesource.com/setup_20.x | bash -
  apt-get install -y -q nodejs
fi

step "swap (the web build needs ~1.5 GB; small shapes get 2 GB of swap)"
mem_mb=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
if [ "$mem_mb" -lt 6000 ] && ! swapon --show | grep -q .; then
  if fallocate -l 2G /swapfile 2>/dev/null && chmod 600 /swapfile \
      && mkswap /swapfile >/dev/null && swapon /swapfile; then
    grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  else
    rm -f /swapfile
    echo "    (no swap: not allowed here)"
  fi
fi

step "service user"
id "$SVC" >/dev/null 2>&1 || useradd -m -s /bin/bash "$SVC"

step "code ($BRANCH)"
if [ ! -d "$ROOT/.git" ]; then
  as_svc git clone --branch "$BRANCH" "$REPO" "$ROOT"
else
  echo "    checkout exists: the supervisor keeps it current"
fi
as_svc git -C "$ROOT" config pull.ff only
mkdir -p "$ROOT/.run" "$ROOT/backups" && chown -R "$SVC:$SVC" "$ROOT/.run" "$ROOT/backups"

step "python environment"
as_svc python3 -m venv "$ROOT/.venv"
as_svc "$ROOT/.venv/bin/pip" install -q --upgrade pip wheel
as_svc "$ROOT/.venv/bin/pip" install -q -e "$ROOT[eightsleep]"
as_svc "$ROOT/.venv/bin/pip" install -q -r "$ROOT/dashboard/api/requirements.txt"
# What the PC's watchdog installs on the side: onnxruntime (the OpenVitals morning stager),
# httpx + h2 (Apple push: alarms and the night Live Activity), scikit-learn (the stager's
# nightly retraining). Each optional: the feature that needs it is skipped without it.
for pkg in onnxruntime "httpx h2" scikit-learn; do
  as_svc "$ROOT/.venv/bin/pip" install -q $pkg || echo "    $pkg unavailable: the feature that needs it is skipped"
done

step "open-source model sidecar (.run/venv-oss: SleepECG, circadian, thermal comfort; optional)"
if [ ! -x "$ROOT/.run/venv-oss/bin/python" ]; then
  as_svc python3 -m venv "$ROOT/.run/venv-oss" \
    && as_svc "$ROOT/.run/venv-oss/bin/pip" install -q sleepecg circadian pythermalcomfort \
    || echo "    sidecar not built: SleepECG and the body-clock model are skipped until it is"
fi

step "settings (deploy/.env)"
ENVF="$ROOT/deploy/.env"
if [ ! -f "$ENVF" ]; then
  rand() { head -c "$1" /dev/urandom | od -An -tx1 | tr -d ' \n'; }
  cat > "$ENVF" <<EOF
# Written by deploy/cloud/install.sh. The PC's settings arrive with 'sleepctl import' and are
# merged under the server's own keys below (deploy/cloud/sleepctl.py: SERVER_KEYS).
SLEEPCTL_DB=$ROOT/sleepctl.db
SLEEPCTL_HOST=cloud
SLEEPCTL_LIVE=1
# Read-only until 'sudo sleepctl go-live': the PC drives the bed until then.
SLEEPCTL_DRY_RUN=1
# A public address: the login is ON (the app signs in once).
SLEEPCTL_NO_LOGIN=0
SLEEPCTL_LAN_NO_LOGIN=0
SLEEPCTL_VERITY=0
BCG_INGEST_OPEN=0
JWT_SECRET=$(rand 32)
DASHBOARD_USER=admin
DASHBOARD_PASSWORD=$(rand 9)
TZ=America/New_York
DEPLOY_BRANCH=$BRANCH
HEALTH_BRANCH=health-cloud
EOF
  chown "$SVC:$SVC" "$ENVF"
fi
chmod 600 "$ENVF"

step "web dashboard (next build)"
if [ ! -f "$ROOT/dashboard/web/.next/BUILD_ID" ]; then
  ( cd "$ROOT/dashboard/web" && as_svc npm ci --no-audit --no-fund \
      && as_svc env NODE_OPTIONS=--max-old-space-size=1536 NEXT_TELEMETRY_DISABLED=1 npm run build ) \
    || echo "    web build failed: the API still works; the supervisor retries on the next update"
fi

step "database"
as_svc env SLEEPCTL_DB="$ROOT/sleepctl.db" PYTHONPATH="$ROOT:$ROOT/dashboard/api" \
  "$ROOT/.venv/bin/python" -c "from app.db import init_schema; init_schema()" \
  || echo "    schema init deferred to the API's first start"

step "command line (sleepctl)"
ln -sf "$ROOT/deploy/cloud/sleepctl.py" /usr/local/bin/sleepctl
chmod +x "$ROOT/deploy/cloud/sleepctl.py" "$ROOT/deploy/cloud/supervisor.py" "$ROOT/deploy/cloud/import_receiver.py" 2>/dev/null || true

step "Tailscale (the server's HTTPS address; joining needs one click: 'sudo sleepctl setup')"
command -v tailscale >/dev/null || curl -fsSL https://tailscale.com/install.sh | sh \
  || echo "    tailscale not installed: 'sudo sleepctl setup' retries"

if [ "$NO_SYSTEMD" = 1 ]; then
  step "systemd skipped (SLEEPCTL_NO_SYSTEMD=1)"
  exit 0
fi

step "services"
for f in "$ROOT"/deploy/cloud/systemd/*; do
  sed "s#@ROOT@#$ROOT#g; s#@USER@#$SVC#g" "$f" > "/etc/systemd/system/$(basename "$f")"
done
systemctl daemon-reload
systemctl enable --now sleepctl-api.service sleepctl-web.service sleepctl-supervisor.timer
systemctl enable sleepctl-daemon.service       # starts once .run/imported exists
systemctl start sleepctl-daemon.service || true

echo
echo "============================================================"
echo " SleepController is installed."
echo " Next:  sudo sleepctl setup     (HTTPS address through Tailscale: one click)"
echo " Then:  sudo sleepctl import    (bring your history over from the PC)"
echo " Status any time:  sleepctl status"
echo "============================================================"
