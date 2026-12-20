# Development monitor on pandaserver02

[Development](https://epic-devcloud.org/dev/) uses the same accounts, database
and operations agent as [production](https://epic-devcloud.org/prod/).
Changes to data and requests for work have their usual effects. The yellow
**DEV** menu lists the revisions in the running process. The
response header X-SWF-Dev-Release identifies the build.

## Deploy

Work in /data/wenauseic/swf-dev/src/swf-monitor on dev/monitor-v50.
The usual baseline checkout supplies production deployments. Promote a
tested change there separately. The production deploy scripts refuse to run
from this dev tree.

After committing and pushing the development branch, run as wenauseic on
pandaserver02:

```sh
cd /data/wenauseic/swf-dev/src/swf-monitor
/usr/bin/python3.11 -I deploy/dev/deploy.py check
/usr/bin/python3.11 -I deploy/dev/deploy.py deploy
```

The deployment exports committed sources to a new directory. For TeamComms,
work in /data/wenauseic/swf-dev/src/teamcomms-ai on dev/scroll-site. Push the
branch and pin its full commit in the development monitor's requirements.txt.
Each release imports its own copy of TeamComms. The other sibling worktrees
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

Create the named development worktree from the coordinated monitor baseline
and the detached siblings from their corresponding repositories in
/data/wenauseic/github. Run the following once from the development checkout.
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
