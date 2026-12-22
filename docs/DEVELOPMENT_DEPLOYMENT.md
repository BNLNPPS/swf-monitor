# Development monitor on pandaserver02

[Development](https://epic-devcloud.org/dev/) uses the same accounts, database
and operations agent as [production](https://epic-devcloud.org/prod/).
Changes to data and requests for work have their usual effects. The yellow
**DEV** menu lists the revisions in the running process. The
response header X-SWF-Dev-Release identifies the build.

## Deploy

Use the current `infra/baseline-vNN` in `~/github/swf-monitor` for both
installations. Develop Scroll and Whiteboard directly on
`teamcomms-ai/main`. Push the shared code first. Set `teamcomms-ai` in
[`deploy/dev/revisions.json`](../deploy/dev/revisions.json) to its full commit
and push the baseline. The production pins in `requirements.txt` and
`pyproject.toml` stay together until promotion. Development releases have
their own directory, services, settings and deployment command.

From clean checkouts on pandaserver02, run as wenauseic.

```sh
cd /data/wenauseic/github/teamcomms-ai &&
git pull --ff-only &&
cd ../swf-monitor &&
git pull --ff-only &&
/usr/bin/python3.11 -I deploy/dev/deploy.py check &&
/usr/bin/python3.11 -I deploy/dev/deploy.py deploy
```

The deployment exports committed sources to a new directory. It requires a
TeamComms pin reachable from the pushed main branch, even if main has
advanced since the pin was selected. The other sibling worktrees
must be detached at the commits in [revisions.json](../deploy/dev/revisions.json).
Update each clean checkout and its pin together. The private environment
supplies wrangle-ai at the revision in requirements.txt.
Each release records full revisions, collects its own static assets and runs
the Django system check. Coordinate any compatible schema change separately.
The development deployment never runs migrations on the shared database.

## TeamComms personal data

My board, recording choices and private Dialog turns live outside releases
in /data/wenauseic/swf-dev/personal/teamcomms.sqlite3. Only the service user
has filesystem access. Keep the directory when switching or removing builds.
The prepare step creates missing tables on this separate database only.
Treat this file and any backups as personal data. Older builds cannot serve
its contents. Keep the development connector on the development URL.

The current link selects the release for both services. Each process starts
in the resolved directory so a later switch leaves its imports unchanged.
Both services must answer health checks with the expected release identifier.
A failed activation returns to the former release. To return to the last
successful release explicitly, run:

```sh
/usr/bin/python3.11 -I deploy/dev/deploy.py rollback
```

Inspect the active build in /data/wenauseic/swf-dev/current/revisions.json.
Logs are available with journalctl -u swf-monitor-dev@web -u swf-monitor-dev@mcp.
Retain current and previous releases for rollback. Monitor space on /data.

## Installation

Use the normal monitor and TeamComms checkouts in /data/wenauseic/github.
Create detached worktrees under /data/wenauseic/swf-dev/src for the other
repositories in revisions.json. Run the following once from swf-monitor.
The seed copies installed packages into a separate Python 3.11 environment,
excluding editable loaders. A dependency change requires a compatible
environment before deployment.

```sh
/usr/bin/python3.11 -I deploy/dev/deploy.py seed
install -d -m 0700 /data/wenauseic/swf-dev/personal
sudo install -o root -g root -m 0644 deploy/dev/swf-monitor-dev@.service /etc/systemd/system/
sudo systemctl daemon-reload
/usr/bin/python3.11 -I deploy/dev/deploy.py deploy
sudo systemctl enable swf-monitor-dev@web.service swf-monitor-dev@mcp.service
```

The web worker serves Django and WhiteNoise on loopback port 8010.
Port 8011 serves MCP, TeamComms and server-sent events. The workers use
the existing runtime database role and the shared Channels notification
bus. Development has a separate Django cache namespace and scratch area.
Only the production listener consumes ActiveMQ events. There are no
development bots, schedulers or operations agents.

The [Apache configuration](../deploy/dev/swf-monitor-dev.conf) maps
/swf-monitor-dev/ to the workers. Installation requires a configuration
test and one graceful reload of the shared server. The external swf-remote
service uses the existing HTTPS tunnel. TeamComms generates /dev/teamcomms/
links and uses /dev/teamcomms/browser-csrf for browser writes. Request
references retain the same validation and identity checks as production.
