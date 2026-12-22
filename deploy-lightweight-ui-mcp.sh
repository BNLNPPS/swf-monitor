#!/usr/bin/env bash
#
# Lightweight swf-monitor deploy for UI and MCP development.
#
# This updates the active release in place. It is intentionally not a full
# production release deploy: no venv copy, dependency install, migrations,
# Apache config sync, current-symlink flip, ops-agent restart, or bot restart.
#
# The web app and the MCP service are separate processes that import the same
# Python packages. A deploy that changes any Python therefore updates and
# restarts both, whichever switch was given.

set -euo pipefail
shopt -s inherit_errexit

if [[ "$(realpath "${BASH_SOURCE[0]}")" == /data/wenauseic/swf-dev/* ]]; then
    echo "Production deployment disabled in the development monitor tree." >&2
    exit 1
fi

DEPLOY_ROOT="${SWF_DEPLOY_ROOT:-/opt/swf-monitor}"
CURRENT_DIR="$DEPLOY_ROOT/current"
SHARED_STATIC="$DEPLOY_ROOT/shared/static"
MCP_SERVICE="${SWF_MCP_SERVICE:-swf-monitor-mcp-asgi.service}"

DO_UI=false
DO_MCP=false
DO_STATIC=false
DRY_RUN=false

usage() {
    cat <<'EOF'
Usage: deploy-lightweight-ui-mcp.sh [--ui] [--mcp] [--static] [--dry-run]

Fast in-place deploy for swf-monitor UI/template/view changes and MCP tool
changes only. Use the full deploy for migrations, requirements/venv changes,
Apache config, systemd units, ops-agent code, bot code, or release changes.
This follows the normal dev-area sync workflow: current checkout to active
/opt/swf-monitor/current release, without creating a release directory or
moving the current symlink.

Options:
  --ui       Sync UI/web code and templates; recycle mod_wsgi by touching wsgi.py
  --mcp      Sync MCP code/helpers; restart swf-monitor-mcp-asgi.service
  --static   Also collect and publish static assets
  --dry-run  Show rsync changes and planned process actions without applying
  --help     Show this help

When the selected paths contain a Python change, --ui and --mcp both apply,
whichever was given: the web app and the MCP service import the same code.
Template and static changes restart only what the switch names.

Examples:
  sudo ./deploy-lightweight-ui-mcp.sh --ui
  sudo ./deploy-lightweight-ui-mcp.sh --mcp
  sudo ./deploy-lightweight-ui-mcp.sh --ui --mcp
  sudo ./deploy-lightweight-ui-mcp.sh --ui --static
EOF
}

log() {
    echo "[$(date +'%Y-%m-%d %H:%M:%S')] $*"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --ui)
            DO_UI=true
            ;;
        --mcp)
            DO_MCP=true
            ;;
        --static)
            DO_STATIC=true
            ;;
        --dry-run)
            DRY_RUN=true
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
    shift
done

if [[ "$DO_UI" != true && "$DO_MCP" != true ]]; then
    echo "ERROR: choose --ui and/or --mcp; --static is an add-on" >&2
    usage >&2
    exit 2
fi

if [[ "$DRY_RUN" != true && "$EUID" -ne 0 ]]; then
    echo "ERROR: run with sudo so the active release and systemd service can be updated" >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$SCRIPT_DIR"
SRC_DIR="$REPO_ROOT/src"
TARGET_SRC="$CURRENT_DIR/src"

if [[ ! -d "$SRC_DIR/monitor_app" || ! -f "$SRC_DIR/manage.py" ]]; then
    echo "ERROR: source tree not found at $SRC_DIR" >&2
    exit 1
fi

if [[ ! -d "$TARGET_SRC" || ! -f "$TARGET_SRC/swf_monitor_project/wsgi.py" ]]; then
    echo "ERROR: active deployment source tree not found at $TARGET_SRC" >&2
    exit 1
fi

if [[ -d "$REPO_ROOT/.git" ]]; then
    OUT_OF_SCOPE=$(git -C "$REPO_ROOT" status --short --untracked-files=all \
        | awk '{print $2}' \
        | grep -E '(^requirements|^pyproject\.toml$|^apache-swf-monitor\.conf$|\.service$|^config/apache/|/migrations/|^agents/|/panda/|/testbed_bot/)' \
        || true)
    if [[ -n "$OUT_OF_SCOPE" ]]; then
        echo "ERROR: working tree contains changes outside lightweight UI/MCP scope:" >&2
        echo "$OUT_OF_SCOPE" >&2
        echo "Use the full deploy for these changes, or commit/stash unrelated work before running this script." >&2
        exit 1
    fi
fi

RSYNC_ARGS=(-a --delete --exclude '__pycache__/' --exclude '*.pyc')
if [[ "$DRY_RUN" == true ]]; then
    RSYNC_ARGS+=(--dry-run --itemize-changes)
fi

# The paths each switch leaves out. Called again when a Python change widens
# the switches.
set_excludes() {
    # panda/ ships with the UI sync because its query layer serves the
    # monitor pages; the bot module stays out — a running bot only picks
    # up code at restart, which is full-deploy territory.
    MONITOR_EXCLUDES=(
        --exclude 'migrations/'
        --exclude 'management/'
        --exclude 'panda/bot.py'
        --exclude 'testbed_bot/'
        --exclude 'tests/'
    )
    PCS_EXCLUDES=(
        --exclude 'migrations/'
        --exclude 'management/'
        --exclude 'tests/'
    )
    AI_EXCLUDES=(
        --exclude 'migrations/'
        --exclude 'tests/'
    )

    EPICPROD_EXCLUDES=(--exclude 'tests/')

    if [[ "$DO_MCP" != true ]]; then
        MONITOR_EXCLUDES+=(--exclude 'mcp/')
        EPICPROD_EXCLUDES+=(--exclude 'mcp_tools/')
    fi

    if [[ "$DO_UI" != true ]]; then
        MONITOR_EXCLUDES+=(--exclude 'templates/')
        PCS_EXCLUDES+=(--exclude 'templates/')
        AI_EXCLUDES+=(--exclude 'templates/')
    fi

    if [[ "$DO_STATIC" != true ]]; then
        MONITOR_EXCLUDES+=(--exclude 'static/')
        PCS_EXCLUDES+=(--exclude 'static/')
    fi
}
set_excludes

log "Lightweight deploy source: $REPO_ROOT"
log "Active target: $CURRENT_DIR"

# Installed packages are updated in the deployed venv's own copy. Resolve from
# $CURRENT_DIR: python -c puts cwd first on sys.path, so running this script
# from a tree containing pcs/ would shadow the venv copy.
deployed_package_dir() {
    local package="$1" repo="$2" dir
    dir=$(cd "$CURRENT_DIR" && "$CURRENT_DIR/.venv/bin/python" -c "import $package, os; print(os.path.dirname($package.__file__))")
    case "$dir" in
        "$CURRENT_DIR"/.venv/*) echo "$dir" ;;
        *)
            echo "ERROR: deployed $package resolves outside the deployed venv: $dir" >&2
            echo "Run the full deploy to freeze $repo, then retry." >&2
            exit 1
            ;;
    esac
}

EPICPROD_ROOT="/data/wenauseic/github/swf-epicprod"
SNAPPER_ROOT="/data/wenauseic/github/snapper-ai"
CANARY_ROOT="/data/wenauseic/github/site-canary"
TARGET_PCS=$(deployed_package_dir pcs swf-epicprod)
TARGET_EPICPROD=$(deployed_package_dir swf_epicprod swf-epicprod)
TARGET_SNAPPER=$(deployed_package_dir snapper_ai snapper-ai)
TARGET_CANARY=$(deployed_package_dir canary site-canary)

# Every rsync of code and templates. The Python scan and the deploy both call
# this function, so the scan covers exactly the paths the deploy ships.
sync_code() {
    # The settings ship with every code sync, and first: code that reads a
    # setting the release does not have fails in every process that starts.
    log "Syncing Django settings..."
    rsync "${RSYNC_ARGS[@]}" "$SRC_DIR/swf_monitor_project/settings.py" "$TARGET_SRC/swf_monitor_project/settings.py"

    log "Syncing monitor_app lightweight paths..."
    rsync "${RSYNC_ARGS[@]}" "${MONITOR_EXCLUDES[@]}" "$SRC_DIR/monitor_app/" "$TARGET_SRC/monitor_app/"

    # pcs ships from swf-epicprod as an installed package (migrations and
    # management commands still ride the full deploy only).
    log "Syncing pcs lightweight paths (swf-epicprod -> deployed venv)..."
    rsync "${RSYNC_ARGS[@]}" "${PCS_EXCLUDES[@]}" "$EPICPROD_ROOT/pcs/" "$TARGET_PCS/"

    # The swf_epicprod package (MCP tools, analytics, assessment) ships from
    # swf-epicprod the same way. mcp_tools/ rides --mcp; analytics and
    # assessment serve the web views and the MCP campaign-status tool, so they
    # sync under either flag. The ops agent imports the package too but only
    # picks up code at restart, which is full-deploy territory.
    log "Syncing swf_epicprod lightweight paths (swf-epicprod -> deployed venv)..."
    rsync "${RSYNC_ARGS[@]}" "${EPICPROD_EXCLUDES[@]}" "$EPICPROD_ROOT/swf_epicprod/" "$TARGET_EPICPROD/"

    # snapper_ai ships from snapper-ai as an installed package, views and
    # templates included. Migrations ride the full deploy only.
    log "Syncing snapper_ai lightweight paths (snapper-ai -> deployed venv)..."
    rsync "${RSYNC_ARGS[@]}" --exclude 'migrations/' --exclude 'tests/' "$SNAPPER_ROOT/snapper_ai/" "$TARGET_SNAPPER/"

    # The canary web presentation is independent of its scheduler and agent.
    # Sync only its views and templates; every other canary change takes a full deploy.
    if [[ "$DO_UI" == true ]]; then
        log "Syncing canary web views and templates..."
        rsync "${RSYNC_ARGS[@]}" "$CANARY_ROOT/canary/store/views.py" "$TARGET_CANARY/store/views.py"
        rsync "${RSYNC_ARGS[@]}" "$CANARY_ROOT/canary/store/templates/" "$TARGET_CANARY/store/templates/"
    fi

    log "Syncing ai and help lightweight paths..."
    rsync "${RSYNC_ARGS[@]}" "${AI_EXCLUDES[@]}" "$SRC_DIR/ai/" "$TARGET_SRC/ai/"
    rsync "${RSYNC_ARGS[@]}" "${AI_EXCLUDES[@]}" "$SRC_DIR/help/" "$TARGET_SRC/help/"

    if [[ "$DO_UI" == true ]]; then
        log "Syncing project-level templates and URL routing..."
        rsync "${RSYNC_ARGS[@]}" "$SRC_DIR/templates/" "$TARGET_SRC/templates/"
        rsync "${RSYNC_ARGS[@]}" "$SRC_DIR/swf_monitor_project/urls.py" "$TARGET_SRC/swf_monitor_project/urls.py"
    fi

    if [[ "$DO_MCP" == true ]]; then
        log "Syncing MCP ASGI entrypoint..."
        rsync "${RSYNC_ARGS[@]}" "$SRC_DIR/swf_monitor_project/mcp_asgi.py" "$TARGET_SRC/swf_monitor_project/mcp_asgi.py"
    fi
}

# Print the Python files the deploy would add, change or delete. Compared by
# content: the release is a git copy, so its file times differ from the dev
# tree's for unchanged files.
python_changes() (
    RSYNC_ARGS=(-rlc --delete --dry-run '--out-format=%i %n' --exclude '__pycache__/' --exclude '*.pyc')
    sync_code | sed -nE 's/^(>f[^ ]*|\*deleting) +(.*\.py)$/\2/p'
)

PYTHON_CHANGES=$(python_changes)
if [[ -n "$PYTHON_CHANGES" ]]; then
    log "Python files changed: $(echo "$PYTHON_CHANGES" | paste -sd' ')"
    if [[ "$DO_UI" != true || "$DO_MCP" != true ]]; then
        log "Applying both --ui and --mcp, so the web app and the MCP service run the same code"
        DO_UI=true
        DO_MCP=true
        set_excludes
    fi
fi

sync_code

if [[ "$DO_STATIC" == true ]]; then
    if [[ "$DRY_RUN" == true ]]; then
        log "Would sync project-level static sources, collect static assets, and sync them to $SHARED_STATIC"
    else
        # STATICFILES_DIRS points at src/static, which shadows app static at
        # collectstatic — it must be synced too or stale copies win.
        log "Syncing project-level static sources..."
        rsync "${RSYNC_ARGS[@]}" "$SRC_DIR/static/" "$TARGET_SRC/static/"
        log "Collecting static assets..."
        cd "$TARGET_SRC"
        "$CURRENT_DIR/.venv/bin/python" manage.py collectstatic --noinput --settings=swf_monitor_project.settings
        log "Syncing static assets to shared Apache static directory..."
        rsync -a --delete "$TARGET_SRC/staticfiles/" "$SHARED_STATIC/"
    fi
fi

if [[ "$DO_UI" == true ]]; then
    if [[ "$DRY_RUN" == true ]]; then
        log "Would touch $TARGET_SRC/swf_monitor_project/wsgi.py to recycle mod_wsgi"
    else
        log "Recycling mod_wsgi app by touching wsgi.py..."
        touch "$TARGET_SRC/swf_monitor_project/wsgi.py"
        # Warm the recycled app before finishing: the first request after a
        # recycle pays the cold start, and if that request arrives through
        # the external face (swf-remote proxies this host over the tunnel)
        # the System page reddens on a deployment. The full deploy already
        # health-checks; this is the lightweight equivalent.
        log "Warming the recycled app..."
        for _ in $(seq 1 15); do
            code=$(curl -s -o /dev/null -w '%{http_code}' -m 10 \
                "http://localhost/swf-monitor/" || true)
            if [[ "$code" == "200" || "$code" == "302" ]]; then
                log "App warm (HTTP $code)"
                break
            fi
            sleep 2
        done
    fi
fi

if [[ "$DO_MCP" == true ]]; then
    if [[ "$DRY_RUN" == true ]]; then
        log "Would restart $MCP_SERVICE"
    else
        log "Restarting MCP ASGI worker ($MCP_SERVICE)..."
        systemctl restart "$MCP_SERVICE"
    fi
fi

log "Lightweight UI/MCP deploy complete"
