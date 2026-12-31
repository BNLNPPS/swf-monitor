# Production Deployment Guide

**Complete guide for deploying SWF Monitor to production Apache environment on pandaserver02.**

## Overview

This guide covers the complete production deployment process for the SWF Monitor Django application, including initial infrastructure setup and ongoing deployment updates. The production environment uses Apache with Python 3.11 mod_wsgi to serve the Django application.

Note on usage modes:
- Standalone development mode runs local services under supervisord for convenience.
- Production platform mode relies on central, system-managed services (PostgreSQL, ActiveMQ, Redis, Apache).
Use the system status reporter to see which mode your host supports and which services are available:

```bash
python /eic/u/wenauseic/github/swf-testbed/report_system_status.py
```

## Architecture

**Production Structure:**
```
/opt/swf-monitor/
├── releases/           # Versioned deployments
│   ├── branch-main/
│   └── branch-infra-baseline-vX/
├── current/           # Symlink to active release
├── shared/
│   ├── logs/          # Application logs
│   ├── static/        # Django static files
│   └── uploads/       # File uploads
├── config/
│   ├── apache/        # Apache configuration
│   └── env/
│       └── production.env  # Production environment variables
└── bin/
    └── deploy-swf-monitor.sh  # Deployment automation
```

**Key Components:**
- **Apache HTTP Server**: Serves static files, proxies Django via mod_wsgi for most paths, and ProxyPasses `/swf-monitor/mcp/` to the ASGI worker
- **Python 3.11 mod_wsgi**: WSGI interface for Django application (all paths except `/mcp/`)
- **ASGI worker (uvicorn)**: `swf-monitor-mcp-asgi.service` on `127.0.0.1:8001` serves `/swf-monitor/mcp/` as stateless POST request/response MCP. The ASGI worker isolates MCP failures from the rest of the app.
- **PostgreSQL**: Production database (system-managed)
- **ActiveMQ**: Message broker (system-managed via artemis.service)
- **Redis (Channels layer)**: Required inter-process relay used by the SSE forwarder. Redis/Channels-backed SSE is an integral part of the system whenever remote ActiveMQ client recipients are supported.
- **Mattermost bots**: `swf-panda-bot.service` (DISpatcher) and `swf-testbed-bot.service` — Claude-backed chatbots for `#dispatcher` and `#testbed-bot` channels
- **epicprod-live publisher**: `swf-epicprod-live.service` — tails the epicprod action stream and posts live events to `#epicprod-live` as the `epicprod` bot account (`EPICPROD_LIVE_TOKEN` in production.env; see ACTION_STREAM.md)
- **Release Management**: Automated deployment with Apache-conf sync and ASGI-worker recycle

## Prerequisites

Before starting production deployment, ensure:

1. **System Services Running:**
   - PostgreSQL (postgresql-16.service or equivalent)
   - ActiveMQ/Artemis (artemis.service)
   - Apache HTTP Server (httpd.service)
   - Redis (redis.service) — Required for SSE relay via Django Channels. This is integral to production operation to support remote recipients of ActiveMQ events over HTTPS (SSE).

2. **Development Environment Ready:**
   - SWF testbed development environment set up (see [Development Environment Setup](#development-environment-setup) below)
   - Virtual environment with all dependencies installed
   - All repositories updated to desired branch/tag

3. **System Access:**
   - Root access (sudo) for Apache configuration and deployment
   - Database credentials for production PostgreSQL instance

### Development Environment Setup

To set up an equivalent development environment in any user account:

1. **Clone all repositories as siblings:**
   ```bash
   cd /path/to/your/workspace
   git clone https://github.com/BNLNPPS/swf-testbed.git
   git clone https://github.com/BNLNPPS/swf-monitor.git
   git clone https://github.com/BNLNPPS/swf-common-lib.git
   git clone https://github.com/BNLNPPS/swf-epicprod.git
   git clone https://github.com/BNLNPPS/snapper-ai.git
   # Clone other swf-* agent repositories as needed
   ```

2. **Set up the testbed environment:**
   ```bash
   cd swf-testbed
   source install.sh  # Creates .venv and installs all dependencies
   ```

3. **Configure environment variables:**
   ```bash
   # Copy and customize environment template
   cp ../swf-monitor/.env.example ~/.env
   # Edit ~/.env with your specific configuration
   ```

4. **Set up database (if using local PostgreSQL):**
   ```bash
   cd swf-monitor/src
   source /path/to/swf-testbed/.venv/bin/activate
   python manage.py migrate
   python manage.py createsuperuser
   ```

The production deployment will copy the virtual environment from your development setup, so ensure all required packages are installed in your development `.venv`.

## Initial Production Setup

**⚠️ This setup is performed ONCE when initially installing the production environment.**

### Step 1: Run Apache Deployment Setup

```bash
# From the swf-monitor repository root
sudo ./setup-apache-deployment.sh
```

This automated setup script:

1. **Creates deployment structure** at `/opt/swf-monitor/`
2. **Installs Apache development headers** (httpd-devel)
3. **Compiles Python 3.11 mod_wsgi** in the project virtual environment
4. **Disables system mod_wsgi** to avoid Python version conflicts
5. **Generates LoadModule config** into `/etc/httpd/conf.modules.d/20-swf-monitor-wsgi.conf` (LoadModule + WSGIPythonHome only — loads before `conf.d/` so the module is available when WSGIDaemonProcess is parsed)
6. **Installs the Apache vhost config** by copying the repo canonical `apache-swf-monitor.conf` to `/etc/httpd/conf.d/swf-monitor.conf`. The repo file is the source of truth; `deploy-swf-monitor.sh` keeps live in sync with it on every deploy.
7. **Copies deployment automation** script to `/opt/swf-monitor/bin/`
8. **Creates production environment** template
9. **Tests Apache configuration** (`httpd -t`) and restarts Apache

Note: you must also install the `swf-monitor-mcp-asgi.service` systemd unit from the repo (not automated by this script; one-time bootstrap per host):

```bash
sudo install -o root -g root -m 644 swf-monitor-mcp-asgi.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now swf-monitor-mcp-asgi.service
```

Optional but recommended: install the MCP watchdog timer, which probes the
non-MCP health endpoint plus MCP `initialize` and `tools/list`, and restarts
the ASGI worker if the probe fails:

```bash
sudo install -o root -g root -m 644 swf-monitor-mcp-watchdog.service /etc/systemd/system/
sudo install -o root -g root -m 644 swf-monitor-mcp-watchdog.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now swf-monitor-mcp-watchdog.timer
```

### Step 2: Configure Production Environment

Review and update the production environment configuration:

```bash
sudo nano /opt/swf-monitor/config/env/production.env
```

**Key Configuration Categories:**

- **Security Settings**: `DEBUG=False`, `SECRET_KEY`, `SWF_ALLOWED_HOSTS`
- **Host Configuration**: URLs and hostnames for the production server
- **Database Configuration**: PostgreSQL connection details
- **ActiveMQ Configuration**: Message broker settings and SSL certificates
- **Redis/Channels Configuration**: `REDIS_URL` for Channels channel layer powering SSE relay. Required for remote ActiveMQ recipients; without it, only single-process dev streaming works and is not suitable for production.
- **API Authentication**: Tokens for agent authentication
- **Proxy Settings**: Network proxy configuration

**Note**: The production.env file contains sensitive configuration values that must be customized for your environment.

**⚠️ IMPORTANT: .env is NOT deployed from git.** The `.env` file is in `.gitignore` for security reasons. The deploy script symlinks the release `.env` to `/opt/swf-monitor/config/env/production.env`. When you need to change environment settings (e.g., `ACTIVEMQ_HEARTBEAT_TOPIC`), you must edit the production.env file directly:

```bash
sudo nano /opt/swf-monitor/config/env/production.env
# Then restart Apache to pick up changes:
sudo systemctl restart httpd
```

### Step 3: Deploy First Release

Deploy your first production release:

```bash
# From the swf-monitor checkout, deploy the current coordinated baseline
sudo bash deploy-swf-monitor.sh branch infra/baseline-vNN
```

Use main only after the coordinated baseline has reached its delivery boundary
and has been merged there. During active development, deploying main can omit
work present only on the baseline.

### Step 4: Verify Deployment

Test the production deployment:

```bash
# Test HTTP access
curl https://pandaserver02.sdcc.bnl.gov/swf-monitor/

# Check Apache status
systemctl status httpd

# Check deployment status
ls -la /opt/swf-monitor/current
```

## Ongoing Deployment Updates

**For regular updates to the production environment.**

### Standard Update Process

When your repositories are ready for production update:

```bash
# From the swf-monitor checkout, deploy the current coordinated baseline
sudo bash deploy-swf-monitor.sh branch infra/baseline-vNN

# After a coordinated delivery, an explicitly selected tag is also supported
sudo bash deploy-swf-monitor.sh tag v1.2.3
```

Run the command in the foreground. The script creates an isolated release copy
of the selected Git reference; it does not clone over or switch the shared
development checkout. Before deploying, inspect every local package checkout
that the script freezes into the release virtual environment, including
swf-epicprod, snapper-ai, site-canary, and swf-common-lib.

### swf-epicprod deploys itself

A merge or push to swf-epicprod `main` runs a deploy on this host
through a self-hosted GitHub Actions runner: no deploy, the lightweight
deploy, or the full deploy, chosen from the changed paths, and a stop on
a PCS migration. A session does not deploy its own swf-epicprod push by
hand; it follows the run in that repository's Actions tab. That
lightweight deploy also syncs this repository's dev tree, so pushed
swf-monitor work not yet deployed goes live with it. See
swf-epicprod `docs/AUTODEPLOY.md`.

### Lightweight UI/MCP Deploy

For rapid development on UI and MCP changes, use `deploy-lightweight-ui-mcp.sh`
instead of the full release deploy. This script updates the active release in
place and restarts the processes that need the new code.

The web app (mod_wsgi) and the MCP service (uvicorn) are separate processes
that import the same Python packages, and both write shared cached records such
as the dashboard snapshot. The script first compares the Python files it would
ship with the deployed copies, by content. When any differ, `--ui` and `--mcp`
both apply, whichever was given, and both processes restart on the new code.
Template and static changes restart only what the switch names. The comparison
covers the paths of the given switches: a change under `monitor_app/mcp/` or
`swf_epicprod/mcp_tools/` alone needs `--mcp`.

A run interrupted after the sync leaves no difference for the next run to find;
repeat it with both `--ui` and `--mcp`.

This follows the normal dev-area sync workflow: the source is the current
`github/swf-monitor` checkout, and the target is the active
`/opt/swf-monitor/current` release. It does not create a new release directory
or move the `current` symlink.

Use it for:

- Django UI/view/template/form/helper changes under `src/monitor_app/`,
  `src/templates/`, swf-epicprod's `pcs/`, or URL routing
- Django settings, `src/swf_monitor_project/settings.py`: synced on every run,
  before the code that reads them
- MCP tool changes under `src/monitor_app/mcp/` and helper modules used by MCP
- swf-epicprod's `swf_epicprod/` package: `mcp_tools/` with `--mcp`;
  `analytics/` and `assessment/` under either flag (they serve the web views
  and the MCP campaign-status tool). The ops agent imports the same package
  but picks up new code only at its restart, which is the full deploy.
- site-canary web views and templates only; scheduler, policy, models and
  agent changes require a full deploy
- Static asset changes only when explicitly adding `--static`

Do not use it for:

- database migrations or model/schema changes requiring migrations
- `requirements.txt`, `pyproject.toml`, virtualenv, or dependency changes
- Apache config, systemd units, production env/config changes
- ops-agent code, DISpatcher bot code, or testbed bot code
- release/symlink changes where `/opt/swf-monitor/current` must move

Typical commands from the repo checkout on `pandaserver02`:

```bash
# UI/templates/views: sync code and touch wsgi.py; a Python change adds --mcp
sudo ./deploy-lightweight-ui-mcp.sh --ui

# MCP tools: sync code and restart the MCP ASGI worker; a Python change adds --ui
sudo ./deploy-lightweight-ui-mcp.sh --mcp

# UI plus MCP changes
sudo ./deploy-lightweight-ui-mcp.sh --ui --mcp

# UI changes with CSS/JS/static asset updates
sudo ./deploy-lightweight-ui-mcp.sh --ui --static

# Inspect what would be copied and restarted
./deploy-lightweight-ui-mcp.sh --ui --mcp --dry-run
```

Expected interruption:

- `--ui`: near-zero to a few seconds. The script touches
  `/opt/swf-monitor/current/src/swf_monitor_project/wsgi.py`, causing mod_wsgi
  to reload the Django app on the next request without reloading Apache config.
- `--mcp`: subsecond to a few seconds for MCP calls while
  `swf-monitor-mcp-asgi.service` restarts.
- a Python change under either switch: both of the above.
- no ops-agent or bot interruption.

This is an active-release patch path, not a durable release record. Follow up
with the standard full deploy when the branch is ready to become the production
release baseline.

### What Happens During Deployment

The deployment script automatically:

1. **Validates** the branch/tag exists in GitHub repository
2. **Creates** a new release directory named for the selected branch or tag
3. **Clones** the specified Git reference to the release directory
4. **Copies** development virtual environment from the configured development path
5. **Freezes** editable swf-epicprod, snapper-ai, site-canary, and swf-common-lib checkouts into the release virtual environment when installed
6. **Links** shared resources (logs, production.env, SSL certificates) and ensures the shared HuggingFace cache exists with open perms
7. **Installs** WSGI LoadModule config from release's `config/apache/20-swf-monitor-wsgi.conf` into `/etc/httpd/conf.modules.d/`
8. **Collects** Django static files with `python manage.py collectstatic`
9. **Syncs** static files to shared Apache location
10. **Runs** database migrations with `python manage.py migrate`
11. **Updates** current symlink to point to new release and sets proper ownership
12. **Syncs Apache vhost conf** — compares release's `apache-swf-monitor.conf` with live `/etc/httpd/conf.d/swf-monitor.conf`; if different, timestamped backup + install + `httpd -t` validates, rollback on failure
13. **Reloads** Apache (`systemctl reload httpd`) so mod_wsgi processes pick up the new code and any validated configuration change
14. **Restarts** the ASGI worker (`systemctl restart swf-monitor-mcp-asgi.service`) so uvicorn picks up new code
15. **Restarts** the epicprod operations agent and the canary agent through systemd and checks that each reaches READY. The restart gives the operations agent's doers (its child processes) one minute to finish and then ends them; an ended doer runs again at its next schedule. With `--wait` this step moves to the end of the deploy (see below)
16. **Health-checks** the deployment by hitting `/swf-monitor/api/`
17. **Conditionally restarts** bots and the live publisher when their code changed relative to the previous release
18. **Cleans up** old releases (keeps the last 5)

#### Waiting for the agent's work: `--wait`

`deploy-swf-monitor.sh --wait branch <reference>` is the form for every deploy
that is not urgent. The web app, the ASGI worker, the bots and the publisher
move to the new release at once. The agents are restarted last, when the
operations agent has no doer running, or after 25 minutes. Over two days of its
records the agent was next idle within 2 seconds at the median and within 311
seconds nine times in ten; the longest doer outside the nightly chain, the
storage sweep, takes up to 21 minutes. A nightly `catalog_sync` chain that
starts during the wait is waited out, past the 25 minutes.

Until its restart the agent runs the previous release's code against the new
release's virtual environment and database schema. A change the previous code
cannot run with is deployed without `--wait`, as is an urgent one.


### Deployment Output

Successful deployment shows:

```
[2025-01-13 14:30:15] Deployment completed successfully!
[2025-01-13 14:30:15] Active release: branch-infra-baseline-vNN
[2025-01-13 14:30:15] Git commit: a1b2c3d

Current deployment status:
  Release: branch-infra-baseline-vNN
  Path: /opt/swf-monitor/releases/branch-infra-baseline-vNN
  Current: /opt/swf-monitor/releases/branch-infra-baseline-vNN
```

## Apache Configuration

**Source of truth:** `apache-swf-monitor.conf` in the repo root. The deploy script copies it to `/etc/httpd/conf.d/swf-monitor.conf` on every release whenever it differs from live (with `httpd -t` validation + rollback on failure). Editing the live file directly is safe for emergency triage, but any deploy will re-install the repo canonical — so durable changes belong in the repo file.

**Two-backend layout:**
- mod_wsgi (`WSGIDaemonProcess swf-monitor`) serves `/swf-monitor/*` **except** `/mcp/`
- mod_proxy → ASGI (uvicorn on `127.0.0.1:8001`) serves `/swf-monitor/mcp/` only

Key directives (abridged — see `apache-swf-monitor.conf` for the full file):

```apache
# WSGI tuning — threads absorb bursty concurrency; listen-backlog absorbs retry
# bursts; queue/inactivity/graceful timeouts bound failure modes. Request-count
# and time-based recycling cap retained Python heap growth. No request-timeout
# because it would truncate /api/messages/stream/ SSE long-poll.
WSGIDaemonProcess swf-monitor \
    python-path=/opt/swf-monitor/current/src:/opt/swf-monitor/current/.venv/lib/python3.11/site-packages \
    python-home=/opt/swf-monitor/current/.venv \
    processes=1 threads=30 \
    listen-backlog=500 queue-timeout=30 \
    maximum-requests=250 restart-interval=1800 \
    inactivity-timeout=300 graceful-timeout=15 \
    display-name=%{GROUP} lang='en_US.UTF-8' locale='en_US.UTF-8'

SetEnv SWF_HOME /opt/swf-monitor

# MCP on ASGI worker — stateless POST request/response MCP.
# Must appear BEFORE WSGIScriptAlias so the proxy takes precedence for /mcp/.
<Location /swf-monitor/mcp/>
    ProxyPass         http://127.0.0.1:8001/swf-monitor/mcp/ timeout=60 keepalive=On disablereuse=On
    ProxyPassReverse  http://127.0.0.1:8001/swf-monitor/mcp/
    RequestHeader set X-Forwarded-Proto "https"
    CacheDisable on
</Location>

WSGIScriptAlias /swf-monitor /opt/swf-monitor/current/src/swf_monitor_project/wsgi.py process-group=swf-monitor
WSGIPassAuthorization On

Alias /swf-monitor/static /opt/swf-monitor/shared/static

<Location /swf-monitor>
    Header always set X-Content-Type-Options nosniff
    Header always set X-Frame-Options DENY
    Header always set X-XSS-Protection "1; mode=block"
</Location>
```

**LoadModule** is in a separate file (`/etc/httpd/conf.modules.d/20-swf-monitor-wsgi.conf`) generated by `setup-apache-deployment.sh` at bootstrap and re-installed from the repo's `config/apache/` on every deploy. The prefix `conf.modules.d/` (vs `conf.d/`) matters — Apache loads that directory first, so the module is available when `WSGIDaemonProcess` is parsed.

## Service Management

### Apache Control

```bash
# Reload configuration (for deployments)
sudo systemctl reload httpd

# Restart Apache (for configuration changes)
sudo systemctl restart httpd

# Check Apache status
sudo systemctl status httpd

# View Apache logs
sudo tail -f /var/log/httpd/error_log
sudo tail -f /var/log/httpd/access_log
```

### ASGI Worker (MCP endpoint)

`/swf-monitor/mcp/` is served by `swf-monitor-mcp-asgi.service`, a uvicorn ASGI worker bound to `127.0.0.1:8001`. Apache ProxyPasses to it.

```bash
# Restart (picks up new Python code — uvicorn does not re-read files)
sudo systemctl restart swf-monitor-mcp-asgi.service

# Status
sudo systemctl status swf-monitor-mcp-asgi.service

# Logs
sudo journalctl -u swf-monitor-mcp-asgi.service -f
```

The deploy script restarts this unit on every deploy; manual restart is only needed for targeted code changes or recovery from a crash-loop. The MCP endpoint is operated as stateless POST request/response MCP on this host; long-lived GET/SSE streaming is not an operational dependency.

Health checks:

```bash
# Non-MCP health endpoint: verifies Django and default DB connectivity
curl http://127.0.0.1:8001/swf-monitor/api/mcp-health/

# Full local watchdog probe without restart
/opt/swf-monitor/current/.venv/bin/python /opt/swf-monitor/current/scripts/mcp_watchdog.py
```

The ASGI worker also hosts the read-only JLab and BNL Rucio toolsets under
`jlab_rucio_*` and `bnl_rucio_*`. It loads the maintained client from
`RUCIO_MCP_MODULE_PATH`; JLab uses the local `eicread` configuration and BNL
uses `RUCIO_BNL_X509_PROXY` (falling back to `X509_USER_PROXY`). The proxy and
cached catalog tokens remain on swf-testbed. After changing Rucio credentials
or the client implementation, restart `swf-monitor-mcp-asgi.service` and make
one read call to each catalog; `tools/list` alone proves registration, not
authentication.

### MCP Watchdog

If installed, `swf-monitor-mcp-watchdog.timer` runs once per minute and invokes
`scripts/mcp_watchdog.py --restart`. The probe checks:

1. `/swf-monitor/api/mcp-health/`
2. MCP `initialize`
3. MCP `tools/list`

Failures are visible in the timer/service journal. The watchdog is deliberately
an external HTTP probe rather than an in-process Django management command.

### Mattermost Bots

```bash
sudo systemctl restart swf-panda-bot.service
sudo systemctl restart swf-testbed-bot.service
sudo systemctl restart swf-epicprod-live.service
sudo journalctl -u swf-panda-bot.service -f
```

`swf-panda-bot.service` can also launch the standalone corun MCP server when
`CORUN_API_TOKEN` is present in `production.env`. The bot uses it to queue codoc
generation jobs through prod corun-ai and deliberately does not expose corun-ai's
long-polling `wait_for_job` tool. On startup, the bot registers or refreshes a
corun-ai notification subscription pointing at:

```text
https://pandaserver02.sdcc.bnl.gov/swf-monitor/api/corun-callback/
```

corun-ai posts terminal job notices to that endpoint, and swf-monitor posts a
simple completion/failure/cancel notice to the configured Mattermost channel
(`MATTERMOST_CHANNEL`, normally `dispatcher`). Required/optional env vars:

```bash
CORUN_BASE_URL=https://epic-devcloud.org/doc
CORUN_API_TOKEN=<prod corun-ai token>
CORUN_CALLBACK_URL=https://pandaserver02.sdcc.bnl.gov/swf-monitor/api/corun-callback/
CORUN_SUBSCRIPTION_NAME=pandabot-swf-testbed
```

### Application Logs

```bash
# SWF Monitor application logs
sudo tail -f /opt/swf-monitor/shared/logs/swf-monitor.log

# Django debug logs (if DEBUG=True)
sudo tail -f /opt/swf-monitor/current/src/debug.log
```


## Troubleshooting

### Common Issues

**1. Apache won't start:**
```bash
# Check Apache configuration
sudo httpd -t

# Check mod_wsgi module load
sudo httpd -M | grep wsgi
```

**2. Python module errors:**
```bash
# Verify virtual environment
ls -la /opt/swf-monitor/current/.venv/

# Check Python path in Apache error log
sudo tail -f /var/log/httpd/error_log
```

**3. Database connection errors:**
```bash
# Test database connectivity from production.env values
# Check production.env configuration
sudo cat /opt/swf-monitor/config/env/production.env
```

**4. Static files not loading:**
```bash
# Check static files location
ls -la /opt/swf-monitor/shared/static/

# Recollect static files
cd /opt/swf-monitor/current/src
sudo python manage.py collectstatic --clear --noinput
```

**5. Permission errors:**
```bash
# Fix ownership (adjust user:group as needed)
sudo chown -R [user]:[group] /opt/swf-monitor/

# Fix Apache static file permissions
sudo chmod -R 755 /opt/swf-monitor/shared/static/
```

### Diagnostic Commands

```bash
# Check deployment status
ls -la /opt/swf-monitor/current
readlink /opt/swf-monitor/current

# Check Apache mod_wsgi status
sudo httpd -M | grep wsgi

# Test application directly
cd /opt/swf-monitor/current/src
source /opt/swf-monitor/current/.venv/bin/activate
python manage.py check --deploy

# Check all services
sudo systemctl status httpd swf-monitor-mcp-asgi swf-panda-bot swf-testbed-bot postgresql-16 artemis redis
```

## Security Considerations

### Production Checklist

- [ ] `DEBUG=False` in production.env
- [ ] `SWF_ALLOWED_HOSTS` properly configured
- [ ] Strong `SECRET_KEY` set
- [ ] Database credentials secured
- [ ] SSL certificates properly configured
- [ ] File permissions properly set (755 for directories, 644 for files)
- [ ] Production.env file permissions restrictive (600)

### SSL/TLS Configuration

TLS for the host is set in `/etc/httpd/conf.d/10-pandaserver02.conf`, which
the swf-monitor repository does not manage. The host certificate is an
InCommon ACME certificate issued by certbot
(`/etc/letsencrypt/live/pandaserver02.sdcc.bnl.gov/`, server
`acme-us.certinext.io`). Apache reads it through
`/etc/grid-security/hostcert.pem` and `hostkey.pem`, which SCDF's Puppet
links to a fixed version in certbot's archive, `cert1.pem` and
`privkey1.pem` (valid to 2027-04-18). `SSLCertificateChainFile` names
certbot's `chain.pem`. A renewed certificate is a new version in the
archive, so it is served only once those two links point at it, and Puppet
sets them back to the version it names. The chain was once pinned to a fixed InCommon CA 3 file: when the
certificate was replaced by one issued from CA 4 (2026-10-01) and Apache
next reloaded, every client that verifies the chain, the MCP endpoint's
among them, failed with "unable to verify the first certificate" until the
chain was repointed (2026-10-02, backup beside the file).

certbot is run by SDCC's Puppet: a root cron entry (`5 3,15 * * *`) runs
`/opt/puppetlabs/puppet/cache/letsencrypt/renew-pandaserver02.sdcc.bnl.gov.sh`,
a `certbot certonly --keep-until-expiring`. Its deploy hook,
`/etc/letsencrypt/renewal-hooks/deploy/reload-apache.sh`, runs
`apachectl configtest && apachectl graceful`; a certificate installed by
hand needs the same reload.

Renewal is held. On 2026-11-15 the ACME service's renewal-info window had
certbot replace the InCommon certificate with one from SSL.com, which the
grid CA set (`/etc/grid-security/certificates`) does not trust. The same
happened on pandaserver01 and pandamon01. On Torre's word the lineage was
put back on its InCommon version and held there with
distcomp-services `panda-server/certbot-hold.py`:
`autorenew = False` in its renewal configuration, the SSL.com files moved
to `/etc/letsencrypt-held/`, and the live links on version 2 (valid to
2027-05-06). Nothing renews the certificate while the hold stands. The
served certificate is version 1, so a grid-trusted replacement, or version
2, must be linked before 2027-04-18. The rollback and
the full record are in distcomp-services `panda-server/CHANGES.md`,
2026-11-15. The `tls_served_chain` alarm verifies the chain served at this host
and the other endpoints the agents use every five minutes, as the agents
verify it, and fires when it does not verify. By hand:
`openssl s_client -connect pandaserver02.sdcc.bnl.gov:443` (verify return
code 0).

#### The message broker's certificate

ActiveMQ Artemis serves TLS on port 61612 from a keystore of its own,
`/var/lib/swfbroker/etc/broker.ks`, which it reads when it starts. A
certificate that reaches Apache therefore does not reach the broker by
itself: on 2026-12-21 the broker's copy expired and new connections were
refused for ten minutes.

`scripts/refresh-broker-certificate.py` copies the host certificate, its key
and its chain into the keystore. It runs daily at 10:20 ET from
`/etc/cron.d/swf-broker-certificate` and does nothing unless the host
certificate is newer than the broker's. Before it changes anything it checks
that the certificate matches its key, names the host, is in date and
verifies against `full-chain.pem`. It then keeps the old keystore beside the
new one, restarts the broker and reads the certificate the broker serves. If
the new one is not served within a minute, it puts the old keystore back and
does not try that certificate again until run with `--retry`.

After a host certificate is replaced, run it by hand rather than wait for
the daily run. The restart drops the agents' connections, and they
reconnect.

```bash
S=/opt/swf-monitor/current
sudo $S/.venv/bin/python $S/scripts/refresh-broker-certificate.py --check   # report only
sudo $S/.venv/bin/python $S/scripts/refresh-broker-certificate.py
```

Its log is `/opt/swf-monitor/shared/logs/broker-certificate.log`. The
`tls_cert_expiry` alarm reads the broker's certificate as well
([alarms.md](alarms.md), Certificate expiry). The schedule is installed once:

```bash
sudo install -o root -g root -m 644 scripts/broker-certificate.cron /etc/cron.d/swf-broker-certificate
```

#### The PanDA server's certificate

The PanDA server on pandaserver01 (port 25443) carries the same kind of
certificate and failed the same way. Its httpd runs as `atlpan`, which cannot
read `/etc/letsencrypt/live`, so it reads copies in `/opt/panda/etc/certs`
(`hostcert.pem`, `hostkey.pem`, `chain.pem`, owned by `atlpan`) through
`/opt/panda/etc/panda/panda_server-httpd.conf`. On 2026-10-02 the server was
restarted at 14:22 ET on the CA 4 certificate while that file still named the
CA 3 intermediate, and pandaharvester01, whose own trust bundle
(`/etc/pki/tls/certs/CA-bundles.pem`, its `ca_cert`) held only the CA 3 path,
fetched no jobs and sent no updates for any queue it serves until 18:43. The
server now serves certbot's chain from that copy, and the harvester's bundle
also trusts the emSign root that the chain ends in (backups beside both files,
dated 2026-10-02). The certbot deploy hook
`/etc/letsencrypt/renewal-hooks/deploy/panda-httpd.sh` copies a renewed
certificate, key and chain there (keeping the old ones in a dated backup
directory), tests the configuration as `atlpan`, and reloads gracefully; a
failed test restores the old files and does not reload. Never point that
configuration at `/etc/letsencrypt/live`: `httpd -t` passes as root, and the
graceful reload, which runs as `atlpan`, then cannot read the file and the
server exits.

### File Permissions

```bash
# Correct ownership (adjust user:group as needed)
sudo chown -R [user]:[group] /opt/swf-monitor/

# Secure environment file
sudo chmod 600 /opt/swf-monitor/config/env/production.env

# Apache-accessible static files
sudo chmod -R 755 /opt/swf-monitor/shared/static/
```

## Monitoring and Maintenance

### Database Backups

`scripts/backup-swfdb.sh` dumps the system database nightly (wenauseic
cron, 01:30) to `/data/swf-shared/db-backups/` — compressed pg_dump
custom format, one file per day. Every run verifies the fresh dump's
table of contents and size before accepting it, then ages out old
dumps: nightlies after 14 days, first-of-month dumps after 400 days.
Credentials are parsed (never bash-sourced) from the deploy
EnvironmentFile. One line per run lands in `backup.log`, ERROR-prefixed
on failure; `cron.log` catches anything outside the script.

Restore:

```bash
pg_restore -h <DB_HOST> -U <DB_USER> -d swfdb --clean --if-exists \
    /data/swf-shared/db-backups/swfdb-<YYYYMMDD>.dump
```

The dumps share the `/data` volume with PGDATA (`/data/pgsql`), so they
protect against logical loss — a bad migration, table deletion,
corruption — not against loss of the volume itself. Host-level and
off-host protection is SCDF's layer.

### Regular Maintenance

1. **Monitor disk space** in `/opt/swf-monitor/releases/` (automatic cleanup keeps 5 releases)
2. **Check Apache error logs** regularly
3. **Monitor database growth** and performance
4. **Update SSL certificates** when needed
5. **Keep development environment updated** (deployment copies .venv from dev)

### Performance Monitoring

```bash
# Check Apache processes
ps aux | grep httpd

# Monitor database connections
# Use appropriate database monitoring commands for your setup

# Check system resources
htop
df -h /opt/
```

## Development Environment Impact

**Important:** The production deployment system copies the virtual environment from your development setup.

This means:
- Keep your development environment updated with production requirements
- Test thoroughly in development before deploying
- Development and production use the same Python packages and versions
- Your development environment remains unchanged and accessible

## Migration Epoch

The migration history of the project's own applications (`monitor_app`,
`ai`, `pcs`) was reset on 2026-07-15: each app carries a single
`0001_initial` matching the models as of that date, and `swfdb` records
them as applied (faked; the prior 75 history rows are preserved in
`django_migrations_bak_20260715`). A fresh installation creates the
current schema in one migration per app; nothing replays historical
schema evolution. The same reset procedure applies if the history ever
warrants collapsing again: back up `django_migrations`, delete the
apps' migration files and rows, `makemigrations`, `migrate --fake`,
and verify a scratch-database migration from zero matches the live
schema.

## Support and Documentation

- **Main Documentation**: [swf-monitor README](../README.md)
- **Development Guide**: [SETUP_GUIDE.md](SETUP_GUIDE.md)
- **API Documentation**: [API_REFERENCE.md](API_REFERENCE.md)
- **Parent Project**: [swf-testbed documentation](../../swf-testbed/README.md)

---

*For urgent production issues, check Apache error logs first: `sudo tail -f /var/log/httpd/error_log`*
