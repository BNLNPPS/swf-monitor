# swf-monitor alarms

Alarms are now owned by `swf-monitor` on `pandaserver02`. The old
`swf-remote` alarm code and database remain available for rollback/reference,
but the live alarm dashboard, editor, runtime state, and cron runner are in
this repository.

Lifecycle, per-subscriber feeds, and automated response are specified in
[ALARM_QUEUE.md](ALARM_QUEUE.md); pings, dated obligations carried at
their own severity, in [PINGS.md](PINGS.md).

Delivery into all subscribed running Claude Code and Codex sessions is designed
in [ALARM_AI_DELIVERY.md](ALARM_AI_DELIVERY.md).

## Runtime

- Dashboard: `/swf-monitor/alarms/`
- External face: `/prod/alarms/` through `swf-remote`, proxied to monitor
- Engine code: `alarms/swf_alarms/`
- Engine install: `/opt/swf-monitor/shared/alarms-venv`
- Engine config: `/opt/swf-monitor/config/alarms/config.toml`
- Engine logs: `/opt/swf-monitor/shared/logs/swf-alarms/`
- Cadence: every 5 minutes via cron

The alarm engine is standalone. It does not boot Django. It reads alarm
configuration and writes event/run state directly through psycopg against the
monitor Postgres `entry`, `entry_context`, and `entry_version` tables.

## Email

The alarm engine sends through the configured channel in `config.toml`.
Production on `pandaserver02` uses the BNL internal SMTP relay
`rcf.rhic.bnl.gov:25` with sender `no-reply@swf-alarm-group.bnl.gov`;
username/password are not required for internal relay from that host.
AWS SES remains available as a fallback provider in `notify.py`.

## Data Model

Rows use a tjai-style generic entry model.

| Context | Kind | Meaning |
|---|---|---|
| `swf-alarms` | `alarm` | One configured alarm. `data.entry_id` names the Python module. `data.enabled` gates email only. |
| `swf-alarms` | `event` | One firing instance. `data.clear_time` null means active. |
| `swf-alarms` | `engine_run` | One engine tick, with aggregate and per-alarm counters. |
| `teams` | `team` | Recipient aliases such as `@prodops`. |

The imported cutover state from `swf-remote` contained 2 contexts, 17,554
entries, and 38 versions: 2 alarm configs, 67 events, 17,484 engine runs, and
1 team.

## Detection Flow

1. Load all non-archived `kind='alarm'` entries.
2. Import `swf_alarms.alarms.<name>` from `data.entry_id`.
3. Call `detect(client, params)`.
4. Create or update event rows using stable `dedupe_key` values.
5. Clear events that are no longer detected on a successful tick.
6. If email is enabled for that alarm and the run is not `--dry-run`, bundle
   new/renotified detections into one email for that alarm.

`data.enabled=False` means "silent": detection still runs, event rows still
update, and the dashboard remains truthful. To stop an alarm algorithm entirely,
archive the alarm row.

An event keeps the title and text of its first detection. Both therefore
state dates and times, never an age: "certificate expired 2026-12-13", not
"expired 5 days ago" (Torre Wenaus, 2026-12-21: "do not use ago in fixed
text, use dates"). `et()` in `swf_alarms.common` formats a time for a title.

## Adding a New Alarm

1. Add `alarms/swf_alarms/alarms/<name>.py`.
2. Expose a `PARAMS` dict and `detect(client, params)`.
3. Yield `Detection(...)` objects from `swf_alarms.common`.
4. Share helper code under `swf_alarms/common/`.
5. Add a corresponding `Entry(kind='alarm', context='swf-alarms')` with
   `data.entry_id='alarm_<name>'` and `data.enabled=False`.

**New alarms are email off.** An alarm is created with `data.enabled=False`
and stays that way until Torre turns its email on; the engine treats a
missing flag as off. Detection, events and the dashboard work the same
either way.

The engine dispatches by module name. There is no central registry.

## swf-remote Boundary

`swf-remote` no longer owns alarm runtime or copied alarm navigation. It
preserves monitor-rendered production navigation and replaces only the local
auth block. `/prod/alarms/...` is a proxy to monitor.

Old `swf-remote` alarm files are intentionally retained for rollback/reference.
Do not delete them as part of routine monitor-side alarm work.

## Production host disk headroom

The `host_disk_space` detector reads the existing host reports for
`osgsub01`, `pandaharvester01`, `pandaharvester02`, and `pandaserver01`.
It raises one incident per host at `warn_used_percent` (default 90), with
the affected filesystem, percent used and GB available to the service
account. This complements the platform alarm's existing monitor-host
volume check. The reporter cadence is two minutes on the OSG submit host
and five minutes on the other hosts; the alarm engine runs every five
minutes. Reports older than `stale_after_minutes` (default 15), missing
measurements and failed reads remain visible as monitoring incidents.
Fresh readings below the threshold clear the incident automatically.

Configuration is an ordinary alarm entry, `alarm_host_disk_space`.
Detection is active with email off by default; events appear in Alarms
and Production now through the existing shared feed. Only an explicit
operator decision enables email. This prevents the 25 October OSG failure
mode: `/var` and `/data` share a volume which filled, preventing HTCondor
from starting even though the root volume still had free space.

## Stalled production queues

The `queue_stalled` detector raises one event per production queue that has
jobs waiting in PanDA and none running, when either holds:

- every pilot that ended since the last one that worked failed or was
  cancelled: at least `min_failed_pilots` (5), the first of them at least
  `failing_hours` (2) ago. The event carries the newest pilot's error, which
  names the cause, such as an expired certificate at the site's compute
  element;
- at least `min_waiting_jobs` (20) production jobs have each waited
  `waiting_hours` (24) or longer.

Zero running alone does not raise: a site's batch system can hold pilots
queued for many hours, and a canary job waits alone between passes. A queue
in a declared downtime is left out. The event clears when a job runs or
nothing waits. The watched queues are the `queues` parameter of the alarm
entry, `alarm_queue_stalled`.

The detector reads `/api/panda/queue-supply/`: each queue with jobs waiting,
its waiting and running jobs, and its pilots (Harvester workers of the last
14 days) since the last one that worked. Replayed over the 60 days to
2026-12-18, the failing-pilots rule raises four times, each a queue that
took no pilots.

## Pilots that can start

The `pilot_supply` detector raises one event for a queue that is short of
pilots that can start while jobs wait for them. Harvester keeps 600 pilots
waiting at the OSG pool, or as many as there are activated jobs when those
are fewer. The event is raised when, for ten minutes or longer, fewer than
half of that number can start, so at fewer than 300 when work is plentiful.
A waiting pilot can start when it has never started and the image allocator
has cleared it. The event clears when half of those due can start again.

The judgment is the monitor's (`monitor_app/pilot_supply.py`), read from
`/api/panda/pilot-supply/`, and is the one the computing-centre room's pilot
supply line shows ([COMP_SNAPSHOT.md](COMP_SNAPSHOT.md), Health). The event is
raised, or stays, also when the submit host has reported no count for 15
minutes while at least `min_waiting_jobs` (100) jobs wait. A queue in a
declared downtime is left out. The watched queue is the `queues` parameter of
the alarm entry, `alarm_pilot_supply`: BNL_OSG_PanDA_1, whose submit host
reports the count ([OSG_SUBMIT_REPORTER.md](OSG_SUBMIT_REPORTER.md)).

Replayed over the submit host's counts of waiting pilots from 2026-12-20 to
2026-12-27, the rule raises once, on 2026-12-26 from 13:20 to 14:24 ET, when Harvester had stopped
submitting.

## Jobs no node can take

The `image_mismatch` detector raises one event per task with jobs waiting at a
queue whose pilots do not serve the container image the jobs name, or whose
jobs name none. A pilot bound to an image is given only jobs that name it,
while Harvester counts every waiting job and keeps starting nodes, each of
which ends without work. The event names the task, its owner, the image asked
for and the image served; it clears when none of the task's jobs waits there.

The judgment is the rule that admits submissions to the queue
(`swf_epicprod.queues.image_problem`), read from `/api/panda/image-mismatch/`.
When the image served is not known, the endpoint returns an error and events
stay as they are. The watched queue is the `queues` parameter of the alarm
entry, `alarm_image_mismatch`: NERSC_Perlmutter_epic_es. A job counts after
`waiting_minutes` (5).

## Output datasets of ended tasks

The `dataset_content` detector raises one event per ended production task whose
output datasets do not hold exactly one file for each of its jobs: a job's file
is missing, a job has two, an entry has no file on any storage, or a file
belongs to no job. For an Event Service task, missing and doubled are counts of
events. It reads the cached product `dataset_check`, written hourly
by the operations agent (swf-epicprod `docs/EPICPROD_VALIDATION.md`, Dataset
check), and raises nothing of its own beyond it. An event clears at the first
check that finds the task sound.

One further event, `dataset_content:stopped`, is raised when the check has not
run for `max_age_hours` (3).

## Certificate expiry

The `tls_cert_expiry` detector raises a ping for a host certificate that is
within `warn_days` (7) of expiry, expired, unreadable, or served without its
intermediate. An expiry reached while the warning stands is a new event: the
"expires" event clears and an "expired" one is raised. The detector covers
two sets, each a parameter of the alarm entry,
`alarm_tls_cert_expiry`:

- `hosts`: the PanDA, OSG and monitor service hosts, the message broker
  (`pandaserver02.sdcc.bnl.gov:61612`) and the storage doors, read by the
  detector itself on every run. The broker's certificate is a copy that a
  daily job keeps current; when it is reported, see
  [PRODUCTION_DEPLOYMENT.md](PRODUCTION_DEPLOYMENT.md), The message broker's
  certificate;
- `compute_elements`: the compute elements of the sites pilots are submitted
  to, JLab (`osg-ce-2.jlab.org:9619`) and GREX
  (`grex-osg-ce-01.hpc.umanitoba.ca:9619`). The harvester reporter on
  pandaharvester01 reads them hourly
  ([HARVESTER_REPORTER.md](HARVESTER_REPORTER.md)), and the detector judges
  its record. One with no good reading for `compute_element_stale_hours`
  (24) is reported as unreadable.

To cover another compute element, add it to `COMPUTE_ELEMENTS` in
`scripts/harvester-reporter.py`, install the reporter, and add it to the
alarm's `compute_elements` parameter.
