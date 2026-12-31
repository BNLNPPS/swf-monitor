#!/bin/bash
# Require bash (fail fast if invoked under another shell)
if [ -z "${BASH_VERSION:-}" ]; then
    echo "This script must be run with bash. Try: bash $0 \"$@\"" >&2
    exit 1
fi
#
# SWF Monitor Deployment Script
# Usage: deploy-swf-monitor.sh [--wait] {tag|branch} <reference>
#
# --wait: the web part goes live at once; the prod-ops agent is restarted when
# it has no doer running, or after 25 minutes. For every deploy that is not
# urgent. Without it the restart ends the doers still running after a minute.
#
# This script is used to deploy the specified branch to the production apache
# system service on pandaserver02.sdcc.bnl.gov
#
# Examples:
#   deploy-swf-monitor.sh --wait branch infra/baseline-v18
#   deploy-swf-monitor.sh branch main
#   deploy-swf-monitor.sh tag tagName        (tags not in use as of 9/2025)
#
# See docs/PRODUCTION_DEPLOYMENT.md for complete documentation

set -e

if [[ "$(realpath "${BASH_SOURCE[0]}")" == /data/wenauseic/swf-dev/* ]]; then
    echo "Production deployment disabled in the development monitor tree." >&2
    exit 1
fi

DEPLOY_ROOT="/opt/swf-monitor"
REPO_URL="https://github.com/BNLNPPS/swf-monitor.git"
CURRENT_USER="wenauseic"

log() {
    echo "[$(date +'%Y-%m-%d %H:%M:%S')] $1"
}

if [[ $EUID -ne 0 ]]; then
   echo "This script must be run as root (with sudo)" 
   exit 1
fi

WAIT_FOR_AGENT=false
if [ "${1:-}" = "--wait" ]; then
    WAIT_FOR_AGENT=true
    shift
fi

if [ $# -ne 2 ]; then
    echo "Usage: $0 [--wait] {tag|branch} <reference>"
    echo ""
    echo "Examples:"
    echo "  $0 tag infra/baseline-v17"
    echo "  $0 --wait branch infra/baseline-v18"
    exit 1
fi

REF_TYPE="$1"
REF_VALUE="$2"

case "$REF_TYPE" in
    tag)
        GIT_REF="$REF_VALUE"
        DEPLOY_NAME="$REF_VALUE"
        ;;
    branch)
        GIT_REF="$REF_VALUE"
        DEPLOY_NAME="branch-$(echo $REF_VALUE | sed 's|/|-|g')"
        ;;
    *)
        echo "Invalid reference type: $REF_TYPE. Use 'tag' or 'branch'"
        exit 1
        ;;
esac

# Never during the nightly catalog_sync chain. The deploy restarts the
# prod-ops agent, which ends the chain mid-step, and the chain does not
# resume: on 2026-10-01 a 03:10 deploy killed file_events_measure and the
# delivery rebuild, and the campaign plan stayed a day stale. The agent keeps
# CHAIN_MARKER while the chain runs (pid, start, current step); a marker whose
# pid is the running agent refuses the deploy before anything is built. A
# marker left by a dead agent is ignored. SWF_DEPLOY_DURING_CHAIN=1 overrides:
# the chain is lost and reruns at its next schedule.
CHAIN_MARKER="$DEPLOY_ROOT/shared/run/catalog-sync.running"
chain_running() {
    [ -f "$CHAIN_MARKER" ] && [ "${SWF_DEPLOY_DURING_CHAIN:-0}" != "1" ] || return 1
    local mark_pid agent_pid
    mark_pid=$(sed -n 's/^pid=//p' "$CHAIN_MARKER" | head -1)
    agent_pid=$(systemctl show -p MainPID --value epicprod-ops-agent.service 2>/dev/null || echo 0)
    [ -n "$mark_pid" ] && [ "$mark_pid" = "$agent_pid" ] && kill -0 "$mark_pid" 2>/dev/null
}
if chain_running; then
    echo "REFUSED: the nightly catalog_sync chain is running in the prod-ops agent"
    echo "  (started $(sed -n 's/^started=//p' "$CHAIN_MARKER"), step $(sed -n 's/^step=//p' "$CHAIN_MARKER"))."
    echo "  A deploy restarts the agent and loses the chain. Deploy after it ends, or"
    echo "  set SWF_DEPLOY_DURING_CHAIN=1 to deploy anyway (the chain reruns at its next schedule)."
    exit 3
fi

# Unique staging directory per deploy: the release 'current' serves is
# never deleted or rebuilt in place. The whole build happens here while
# the old release keeps serving; the current symlink flips to the fully
# built release near the end. Cutover is atomic and rollback is
# repointing current at the previous release.
RELEASE_DIR="$DEPLOY_ROOT/releases/$DEPLOY_NAME-$(date +%Y%m%d-%H%M%S)"

log "Starting deployment of $REF_TYPE '$REF_VALUE' to '$(basename "$RELEASE_DIR")'"

# Verify the branch/tag exists before proceeding
log "Verifying $REF_TYPE '$REF_VALUE' exists in repository..."
if ! git ls-remote --exit-code --heads --tags "$REPO_URL" "$GIT_REF" >/dev/null 2>&1; then
    echo "ERROR: $REF_TYPE '$REF_VALUE' does not exist in repository $REPO_URL"
    exit 1
fi

log "Creating release directory: $RELEASE_DIR"
mkdir -p "$RELEASE_DIR"

# Clone repository
log "Cloning repository..."
cd "$RELEASE_DIR"
git clone --single-branch --branch "$GIT_REF" "$REPO_URL" . || {
    echo "ERROR: Failed to clone $REF_TYPE '$REF_VALUE'"
    rm -rf "$RELEASE_DIR"
    exit 1
}

log "Checked out: $(git rev-parse --short HEAD) - $(git log -1 --pretty=format:'%s')"

# Pre-deploy guard: this script SHIPS the shared swf-testbed venv verbatim (the
# cp below) — it does NOT pip install from requirements.txt. So refuse to ship a
# dev venv that has drifted from the declared requirements; otherwise an edited
# pin changes documentation but not what runs. Fix drift by running the
# dev-update (swf-testbed/install.sh) before deploying.
# See ../swf-testbed/docs/installation.md (reqmts => dev-update => prod).
SRC_VENV="/eic/u/wenauseic/github/swf-testbed/.venv"
log "Verifying dev venv is in sync with declared requirements..."
VENV_DRIFT=$("$SRC_VENV/bin/pip" install -r requirements.txt --dry-run 2>&1 | grep -iE 'Would install|Would upgrade' || true)
if [ -n "$VENV_DRIFT" ]; then
    echo "ERROR: dev venv out of sync with requirements.txt — run swf-testbed/install.sh first, then redeploy:"
    echo "$VENV_DRIFT"
    rm -rf "$RELEASE_DIR"
    exit 1
fi
if ! "$SRC_VENV/bin/pip" check >/dev/null 2>&1; then
    echo "ERROR: dev venv has inconsistent dependencies (pip check failed) — fix before deploying:"
    "$SRC_VENV/bin/pip" check || true
    rm -rf "$RELEASE_DIR"
    exit 1
fi
log "Dev venv in sync with declared requirements"

# Copy development virtual environment
log "Copying development virtual environment..."
cp -r /eic/u/wenauseic/github/swf-testbed/.venv .venv
source .venv/bin/activate

# The copied venv carries the dev venv's editable install of swf_monitor,
# whose path file points at the development tree: from any directory that
# does not put this release's src first, the deployed python would import
# monitor_app from the dev tree. Point the path file at this release's src
# so every process in this venv resolves the release, whatever its cwd.
for pth in .venv/lib/python3*/site-packages/__editable__.swf_monitor-*.pth; do
    [ -f "$pth" ] || continue
    echo "$(pwd)/src" > "$pth"
    log "Editable swf_monitor path file -> $(pwd)/src"
done

# Freeze swf-epicprod into the deployed venv. The shared dev venv carries it
# as an editable install (dev ergonomics); shipped verbatim, the deployed venv
# would import the dev working tree live. Reinstalling non-editable here
# snapshots the dev tree state at deploy time, so production picks up
# swf-epicprod changes only on a deliberate deploy.
# Invoke pip as python -m pip: the copied venv's bin/pip script keeps a
# shebang pointing at the source venv, so bare .venv/bin/pip would operate
# on the dev venv, not this one. The python binary binds to its own venv.
if .venv/bin/python -m pip show swf-epicprod >/dev/null 2>&1; then
    log "Freezing swf-epicprod into the deployed venv (non-editable)..."
    .venv/bin/python -m pip install --quiet --force-reinstall --no-deps /data/wenauseic/github/swf-epicprod
    # The root-run build drops a root-owned build/ into the dev tree, which
    # breaks later developer builds — remove it.
    rm -rf /data/wenauseic/github/swf-epicprod/build
fi
# snapper-ai is also editable in the shared development venv. Freeze it into
# the copied release venv so production imports the deployed snapshot rather
# than the development working tree.
if .venv/bin/python -m pip show snapper-ai >/dev/null 2>&1; then
    log "Freezing snapper-ai into the deployed venv (non-editable)..."
    .venv/bin/python -m pip install --quiet --force-reinstall --no-deps /data/wenauseic/github/snapper-ai
    rm -rf /data/wenauseic/github/snapper-ai/build
fi
# site-canary likewise: freeze the store, agent doers, and templates the
# platform serves, so production picks up canary changes only on deploy.
if .venv/bin/python -m pip show site-canary >/dev/null 2>&1; then
    log "Freezing site-canary into the deployed venv (non-editable)..."
    .venv/bin/python -m pip install --quiet --force-reinstall --no-deps /data/wenauseic/github/site-canary
    # The probe sandbox vendors the canary package from this wheel, so a
    # probe ships exactly what this release deployed, never the checkout.
    log "Building the site-canary wheel beside the release for probe sandboxes..."
    mkdir -p wheels
    .venv/bin/python -m pip wheel --quiet --no-deps -w wheels /data/wenauseic/github/site-canary
    rm -rf /data/wenauseic/github/site-canary/build
fi
# swf-common-lib likewise: the copied venv carries its dev editable, which
# resolved agent library code (BaseAgent) to the dev tree in production.
if .venv/bin/python -m pip show swf-common-lib >/dev/null 2>&1; then
    log "Freezing swf-common-lib into the deployed venv (non-editable)..."
    .venv/bin/python -m pip install --quiet --force-reinstall --no-deps /data/wenauseic/github/swf-common-lib
    rm -rf /data/wenauseic/github/swf-common-lib/build
fi

# Verify production environment file exists
if [ ! -f "$DEPLOY_ROOT/config/env/production.env" ]; then
    echo "ERROR: Production environment file not found at $DEPLOY_ROOT/config/env/production.env"
    echo "Please create this file with appropriate production configuration before deploying."
    echo "See docs/PRODUCTION_DEPLOYMENT.md for configuration details."
    exit 1
fi

# Validate subpath configuration for Apache deployment
log "Validating subpath configuration..."
if grep -q "WSGIScriptAlias /swf-monitor" /etc/httpd/conf.d/swf-monitor.conf 2>/dev/null; then
    if ! grep -q "SWF_DEPLOYMENT_SUBPATH=/swf-monitor" "$DEPLOY_ROOT/config/env/production.env"; then
        echo "ERROR: Apache configured for /swf-monitor subpath but production.env missing subpath configuration"
        echo "Required variables in production.env:"
        echo "  SWF_DEPLOYMENT_SUBPATH=/swf-monitor"
        echo "  SWF_STATIC_URL_BASE=/swf-monitor/static/"
        echo "  SWF_LOGIN_REDIRECT=/swf-monitor/home/"
        echo "See docs/PRODUCTION_DEPLOYMENT.md for complete configuration details."
        exit 1
    fi
    log "✅ Subpath configuration validated"
else
    log "ℹ️ No subpath deployment detected in Apache config"
fi

# Link shared resources
# NOTE: .env is NOT deployed from git (it's in .gitignore for security).
# Production uses: $DEPLOY_ROOT/config/env/production.env
# To update production .env settings, edit that file directly.
log "Linking shared resources..."
ln -sf "$DEPLOY_ROOT/shared/logs" "$RELEASE_DIR/logs"
ln -sf "$DEPLOY_ROOT/config/env/production.env" "$RELEASE_DIR/.env"
log "  .env source: $DEPLOY_ROOT/config/env/production.env (edit this file for config changes)"

# Shared caches — writable by both httpd (WSGI) and service users
mkdir -p "$DEPLOY_ROOT/shared/hf_cache"
chmod 777 "$DEPLOY_ROOT/shared/hf_cache"
mkdir -p "$DEPLOY_ROOT/shared/django-cache"
chmod 777 "$DEPLOY_ROOT/shared/django-cache"
# JLab Rucio snapshot files — written by the WSGI process when the
# operator clicks 'Update from Rucio'.
mkdir -p "$DEPLOY_ROOT/shared/rucio-snapshots"
chmod 777 "$DEPLOY_ROOT/shared/rucio-snapshots"
grep -q '^HF_HOME=' "$DEPLOY_ROOT/config/env/production.env" 2>/dev/null || \
    echo "HF_HOME=$DEPLOY_ROOT/shared/hf_cache" >> "$DEPLOY_ROOT/config/env/production.env"
grep -q '^DJANGO_CACHE_DIR=' "$DEPLOY_ROOT/config/env/production.env" 2>/dev/null || \
    echo "DJANGO_CACHE_DIR=$DEPLOY_ROOT/shared/django-cache" >> "$DEPLOY_ROOT/config/env/production.env"

# Install WSGI module configuration if it exists in repository
if [ -f "$RELEASE_DIR/config/apache/20-swf-monitor-wsgi.conf" ]; then
    log "Installing WSGI module configuration..."
    cp "$RELEASE_DIR/config/apache/20-swf-monitor-wsgi.conf" /etc/httpd/conf.modules.d/20-swf-monitor-wsgi.conf
fi

# SSL certificate is already present from git clone if it exists in the repo
if [ -f "$RELEASE_DIR/full-chain.pem" ]; then
    log "SSL certificate found in deployment..."
fi

# Collect static files
log "Collecting static files..."
cd "$RELEASE_DIR/src"
export DJANGO_SETTINGS_MODULE=swf_monitor_project.settings
python manage.py collectstatic --noinput --clear --settings=swf_monitor_project.settings

# Copy static files to shared location
log "Copying static files to shared location..."
rsync -a --delete "$RELEASE_DIR/src/staticfiles/" "$DEPLOY_ROOT/shared/static/"

# Run database migrations
log "Running database migrations..."
python "$RELEASE_DIR/scripts/migrate-swfdb.py" --settings=swf_monitor_project.settings

# Set ownership
log "Setting ownership..."
chown -R "$CURRENT_USER:eic" "$DEPLOY_ROOT"

# The ES close-out's PanDA-client step runs es_closeout.py as a bare script
# under the PanDA client, a path no package import exercises. On 2026-10-28 a
# package-relative import broke it and no dead ES job could be closed for
# hours. Run the step once, with no jobs, from the new release before it
# takes over; a failure keeps the old release serving.
# Paths are absolute: the deploy's working directory has moved by here.
if "$RELEASE_DIR/.venv/bin/python" -m pip show swf-epicprod >/dev/null 2>&1; then
    log "Checking the ES close-out's PanDA-client step in the new release..."
    AS_USER=(sudo -u "$CURRENT_USER" -H)
    [ "$(id -un)" = "$CURRENT_USER" ] && AS_USER=()
    if ! "${AS_USER[@]}" "$RELEASE_DIR/.venv/bin/python" -c 'from swf_epicprod.es_closeout import finish_in_pclient; print(finish_in_pclient([]))'; then
        log "❌ ERROR: the ES close-out's PanDA-client step fails in the new release; current release left in place"
        exit 1
    fi
    log "✅ ES close-out PanDA-client step runs"
else
    log "ℹ️ swf-epicprod not installed in the release; ES close-out check skipped"
fi

# Atomic cutover: the fully built release takes over in one symlink flip
log "Updating current symlink..."
ln -sfn "$RELEASE_DIR" "$DEPLOY_ROOT/current"

# Apache virtual-host conf sync from repo canonical.
# Repo apache-swf-monitor.conf is the source of truth; live is whatever was
# last installed. This catches conf changes in the same deploy that brings
# the code change they go with — no more 6-week drift like dce7abf.
APACHE_CONF_SRC="$RELEASE_DIR/apache-swf-monitor.conf"
APACHE_CONF_DST="/etc/httpd/conf.d/swf-monitor.conf"
if [ -f "$APACHE_CONF_SRC" ]; then
    if ! cmp -s "$APACHE_CONF_SRC" "$APACHE_CONF_DST"; then
        TS=$(date +%s)
        log "Apache conf differs from repo — syncing (backup: ${APACHE_CONF_DST}.bak.$TS)"
        cp "$APACHE_CONF_DST" "${APACHE_CONF_DST}.bak.$TS"
        install -o root -g root -m 644 "$APACHE_CONF_SRC" "$APACHE_CONF_DST"
        if ! httpd -t >/dev/null 2>&1; then
            log "ERROR: httpd -t failed after conf sync — rolling back"
            cp "${APACHE_CONF_DST}.bak.$TS" "$APACHE_CONF_DST"
            httpd -t
            exit 1
        fi
    else
        log "Apache conf matches repo canonical — no sync needed"
    fi
fi

# Apache: reload if running, start if not. Reload is required on every deploy
# to recycle mod_wsgi daemon processes so they pick up new Python code; any
# conf sync just performed rides along on the same reload.
if systemctl is-active httpd >/dev/null 2>&1; then
    log "Reloading Apache (graceful) to pick up new code..."
    systemctl reload httpd
else
    log "Apache was not running — starting..."
    systemctl start httpd
fi

# ASGI worker (MCP endpoint) — uvicorn loads code once at startup and does
# not re-read on file change, so new Python code requires a restart. Bot
# code restarts below follow the same logic with more selective detection;
# here we always restart since the ASGI worker imports the full Django app.
if systemctl is-enabled swf-monitor-mcp-asgi.service >/dev/null 2>&1; then
    log "Restarting ASGI worker (swf-monitor-mcp-asgi) to pick up new code..."
    systemctl restart swf-monitor-mcp-asgi.service
fi

# Prod-ops agent launches doer subprocesses from the release tree, so it moves to
# the new release on every deploy, always through a systemd restart: the stop
# job carries the unit's stop timeout, and BaseAgent's stop is bounded (it stops
# consuming, drains up to its limit, ends the doers still running, exits). A
# working agent loses the doer pass in flight, which reruns on its own schedule;
# the agent's state is logged so the loss is visible. Signalling the process
# directly (systemctl kill) is never used: it leaves no stop job and therefore no
# timeout, and on 2026-09-07 that left the agent wedged in a drain with no bound
# at all. The previous release stays on disk meanwhile (the last five are kept).
restart_agents() {
AGENTS_RESTARTED_AT=$(date '+%Y-%m-%d %H:%M:%S')
if systemctl is-enabled epicprod-ops-agent.service >/dev/null 2>&1; then
    OPS_PID=$(systemctl show -p MainPID --value epicprod-ops-agent.service 2>/dev/null || echo 0)
    OPS_STATE=$(curl -k -s "https://localhost/swf-monitor/api/systemagents/" \
        | "$RELEASE_DIR/.venv/bin/python" -c "import sys, json
d = json.load(sys.stdin)
items = d.get('results', d) if isinstance(d, dict) else d
print(next((a.get('operational_state') or 'UNKNOWN' for a in items
            if a.get('agent_type') == 'PRODOPS' and str(a.get('pid')) == '$OPS_PID'),
           'UNKNOWN'))" 2>/dev/null || echo UNKNOWN)
    if [ "$OPS_PID" = "0" ] || [ "$OPS_STATE" = "READY" ]; then
        log "Restarting prod-ops agent (epicprod-ops-agent, $OPS_STATE) to pick up new code/env..."
    else
        log "Restarting prod-ops agent (epicprod-ops-agent, $OPS_STATE, pid $OPS_PID): its work in flight is ended by the bounded stop and reruns on its schedule"
    fi
    systemctl restart epicprod-ops-agent.service
fi

# The canary agent runs its doers from the release tree the same way; a deploy
# that left it running kept a deleted release as cwd and every probe died at
# shell start (2026-09-01). Restart it every deploy like the prod-ops agent.
if systemctl is-enabled canary-agent.service >/dev/null 2>&1; then
    log "Restarting canary agent (canary-agent) to pick up new code/env..."
    systemctl restart canary-agent.service
fi

# A restarted agent must reach READY. On 2026-10-02 the prod-ops agent could
# not reach the monitor over TLS after a deploy, restart-looped for 19
# minutes, and an operator's pause batch was lost, while the deploy reported
# success on the web health check alone. Wait up to two minutes for each
# restarted agent's "state -> READY" line; fail the deploy loudly otherwise.
AGENT_FAILURES=""
for unit in epicprod-ops-agent canary-agent; do
    systemctl is-enabled "$unit.service" >/dev/null 2>&1 || continue
    ready=false
    for _ in $(seq 1 24); do
        if journalctl -u "$unit.service" --since "$AGENTS_RESTARTED_AT" --no-pager 2>/dev/null \
                | grep -q "state -> READY"; then
            ready=true
            break
        fi
        sleep 5
    done
    if $ready; then
        log "✅ $unit reached READY"
    else
        tls=$(journalctl -u "$unit.service" --since "$AGENTS_RESTARTED_AT" --no-pager 2>/dev/null | grep -c SSLError || true)
        log "❌ ERROR: $unit did not reach READY within two minutes (SSLError lines: $tls); see journalctl -u $unit"
        AGENT_FAILURES="$AGENT_FAILURES $unit"
    fi
done
}

# --wait: return when the prod-ops agent has no doer running, or after
# AGENT_WAIT_S. Doers are the agent's child processes. Over two days of its
# records (2026-12-31) the agent was next idle within 2 s at the median and
# within 311 s nine times in ten; the longest doer outside the nightly chain,
# the storage sweep, takes up to 21 minutes. A nightly chain that starts during
# the wait is waited out, past the limit: it does not resume after a restart.
AGENT_WAIT_S=1500
agent_doers() {
    local pid
    pid=$(systemctl show -p MainPID --value epicprod-ops-agent.service 2>/dev/null || echo 0)
    [ "${pid:-0}" != "0" ] || return 0
    ps --ppid "$pid" -o stat=,args= 2>/dev/null | awk '$1 !~ /^Z/ {
        name = $2; for (i = 2; i <= NF; i++) if ($i ~ /\.(py|sh)$/) { name = $i; break }
        sub(/.*\//, "", name); print name }' | sort -u | tr '\n' ' '
}
wait_for_agent() {
    systemctl is-enabled epicprod-ops-agent.service >/dev/null 2>&1 || return 0
    local start=$SECONDS doers shown=""
    while doers=$(agent_doers); [ -n "$doers" ]; do
        if [ $((SECONDS - start)) -ge "$AGENT_WAIT_S" ] && ! chain_running; then
            log "Prod-ops agent still working after $((AGENT_WAIT_S / 60)) minutes; restarting it: $doers"
            return 0
        fi
        if [ "$doers" != "$shown" ]; then
            log "Waiting for the prod-ops agent's work in flight: $doers"
            shown="$doers"
        fi
        sleep 2
    done
    log "Prod-ops agent idle after $((SECONDS - start)) s"
}

AGENT_FAILURES=""
if [ "$WAIT_FOR_AGENT" = false ]; then
    restart_agents
fi

# Detect bot code changes before health check (bots restart after)
PREV_RELEASE=$(ls -1t "$DEPLOY_ROOT/releases" | sed -n '2p')
PANDA_BOT_CHANGED=false
TESTBED_BOT_CHANGED=false
LIVE_PUBLISHER_CHANGED=false

if systemctl is-enabled swf-panda-bot.service >/dev/null 2>&1; then
    if [ -z "$PREV_RELEASE" ]; then
        PANDA_BOT_CHANGED=true
    elif ! diff -rq "$DEPLOY_ROOT/releases/$PREV_RELEASE/src/monitor_app/panda" \
                     "$RELEASE_DIR/src/monitor_app/panda" >/dev/null 2>&1; then
        PANDA_BOT_CHANGED=true
    elif ! diff -q "$DEPLOY_ROOT/releases/$PREV_RELEASE/src/monitor_app/management/commands/panda_bot.py" \
                    "$RELEASE_DIR/src/monitor_app/management/commands/panda_bot.py" >/dev/null 2>&1; then
        PANDA_BOT_CHANGED=true
    fi
fi

if systemctl is-enabled swf-testbed-bot.service >/dev/null 2>&1; then
    if [ -z "$PREV_RELEASE" ]; then
        TESTBED_BOT_CHANGED=true
    elif ! diff -rq "$DEPLOY_ROOT/releases/$PREV_RELEASE/src/monitor_app/testbed_bot" \
                     "$RELEASE_DIR/src/monitor_app/testbed_bot" >/dev/null 2>&1; then
        TESTBED_BOT_CHANGED=true
    elif ! diff -q "$DEPLOY_ROOT/releases/$PREV_RELEASE/src/monitor_app/management/commands/testbed_bot.py" \
                    "$RELEASE_DIR/src/monitor_app/management/commands/testbed_bot.py" >/dev/null 2>&1; then
        TESTBED_BOT_CHANGED=true
    fi
fi

if systemctl is-enabled swf-epicprod-live.service >/dev/null 2>&1; then
    for publisher_path in management/commands/publish_epicprod_live.py \
            epicprod_logging.py notice_router.py notice_plugins.py live_notices.py; do
        if [ -z "$PREV_RELEASE" ] || \
                ! diff -q "$DEPLOY_ROOT/releases/$PREV_RELEASE/src/monitor_app/$publisher_path" \
                          "$RELEASE_DIR/src/monitor_app/$publisher_path" >/dev/null 2>&1; then
            LIVE_PUBLISHER_CHANGED=true
            break
        fi
    done
fi

# Health check — confirm Apache is serving before restarting bots
log "Performing health check..."
HEALTH_URL="https://pandaserver02.sdcc.bnl.gov/swf-monitor/api/"
HTTP_STATUS=$(curl -k -s -o /dev/null -w "%{http_code}" "$HEALTH_URL" || echo "000")

if [ "$HTTP_STATUS" = "200" ]; then
    log "✅ Health check PASSED - Application responding (HTTP $HTTP_STATUS)"
else
    log "❌ Health check FAILED - Application not responding (HTTP $HTTP_STATUS)"
    echo "WARNING: Deployment completed but application may not be working correctly"
    echo "Check Apache error logs: sudo tail -f /var/log/httpd/error_log"
fi

# Restart bots AFTER health check confirms Apache is up
if [ "$PANDA_BOT_CHANGED" = true ]; then
    log "Bot code changed — restarting PanDA Mattermost bot..."
    systemctl restart swf-panda-bot.service
else
    log "Bot code unchanged — skipping PanDA bot restart"
fi

if [ "$TESTBED_BOT_CHANGED" = true ]; then
    log "Bot code changed — restarting Testbed Mattermost bot..."
    systemctl restart swf-testbed-bot.service
else
    log "Bot code unchanged — skipping Testbed bot restart"
fi

if [ "$LIVE_PUBLISHER_CHANGED" = true ]; then
    log "Publisher code changed — restarting epicprod-live publisher..."
    systemctl restart swf-epicprod-live.service
else
    log "Publisher code unchanged — skipping epicprod-live publisher restart"
fi

# With --wait the agents move to the new release last, when everything else
# is live.
if [ "$WAIT_FOR_AGENT" = true ]; then
    wait_for_agent
    restart_agents
fi

# Cleanup old releases (keep last 5)
log "Cleaning up old releases..."
cd "$DEPLOY_ROOT/releases"
ls -1t | tail -n +6 | xargs rm -rf 2>/dev/null || true

if [ -n "$AGENT_FAILURES" ]; then
    log "❌ DEPLOYMENT INCOMPLETE: agents not running:$AGENT_FAILURES"
    log "Active release: $(basename "$RELEASE_DIR")"
    exit 2
fi
log "Deployment completed successfully!"
log "Active release: $(basename "$RELEASE_DIR")"
log "Git commit: $(cd $RELEASE_DIR && git rev-parse --short HEAD)"

# Show status
log "Current deployment status:"
echo "  Release: $(basename "$RELEASE_DIR")"
echo "  Path: $RELEASE_DIR"
echo "  Current: $(readlink $DEPLOY_ROOT/current)"

# Check if deploy script in repo has diverged from production copy
if [ -f "$RELEASE_DIR/deploy-swf-monitor.sh" ]; then
    if ! diff -q "$DEPLOY_ROOT/bin/deploy-swf-monitor.sh" "$RELEASE_DIR/deploy-swf-monitor.sh" >/dev/null 2>&1; then
        echo ""
        echo "NOTE: deploy-swf-monitor.sh in repo differs from $DEPLOY_ROOT/bin/deploy-swf-monitor.sh"
        echo "Review and update the production copy manually."
    fi
fi
