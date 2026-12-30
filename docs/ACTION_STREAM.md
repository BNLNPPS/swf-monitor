# Action Stream

The action stream is platform machinery: the structured record of what a
system's services do, riding the logging service. epicprod is its first and
principal user — one record per production action — submissions, task operations, sweeps, imports,
configuration edits, assessments — capturing the action, its subject, the
outcome, and the measured duration. It is the raw material for the live view,
for the coming digests and alarms, and for LLM assessment and reporting: the
corpus AI reasons over when it answers "what happened".

![The action stream](action_stream.svg)

Companion docs: [EPICPROD_OPS_AGENT.md](https://github.com/BNLNPPS/swf-epicprod/blob/main/docs/EPICPROD_OPS_AGENT.md) (the agent
whose handlers emit most records), [EPICPROD_OPS.md](https://github.com/BNLNPPS/swf-epicprod/blob/main/docs/EPICPROD_OPS.md) (the
nightly catalog-sync runbook entry). The system-level description lives in the
[ePIC WFMS documentation](https://epic-wfms-docs.readthedocs.io).

## The stream

Records are `AppLog` rows with `app_name='epicprod'` — the action stream is a
namespace within the existing DB-backed swf logging, filterable everywhere
logs are filterable. `instance_name` is the component that performed the
action: `web`, `ops-agent`, `mcp`, `report` (as they come). Log `level`
keeps its universal meaning (INFO/ERROR) and is never repurposed.

Structured fields live in `extra_data`. Reserved keys:

| key | meaning |
|---|---|
| `action` | action identifier, e.g. `task_submit`, `rucio_sweep` |
| `subject_type` / `subject_key` | acted-on object (assessment subject types where applicable) |
| `username` | human or service account driving the action |
| `outcome` | `ok`, `error`, `timeout`, `skipped`, `unrecorded`, `no_log` (a payload log fetch for a job that wrote none) |
| `reason` | short failure cause, required on every non-ok outcome (last stderr line, `rc=N`, or timeout note); also appended to the message text |
| `duration_ms` | measured execution time — required in spirit for sweeps and timed operations |
| `sublevel` | declared importance (below) |
| `live_default` | declared live-stream recommendation (below) |

Any additional keys are free counts and context (`rows_added=…`,
`jedi_task_id=…`, `summary=…`).

## Publication axes: sublevel and live

Two independent axes govern publication; neither touches log level.

**`sublevel`** — the event's importance (the UI presents it as
**Importance**, and filters on it as an at-or-above **importance
threshold**). It means one thing (Torre Wenaus, 2026-10-28: "high should be
made to MEAN something"):

- `high` — a problem a person should look at now: a failure of production
  work or of the machinery behind it, a stop production made by itself (the
  front's task guard pausing a task), a finding of a production problem;
- `normal` — what people and the front do to production and what it
  delivers: submissions, task operations, settings, limits, trials,
  priorities, work released to a site, node exclusions, assessments,
  recoveries, and a maintenance pass's failure, which the alarms follow;
- `low` — routine mechanics: maintenance passes, imports, sweeps and syncs
  that succeed, bookkeeping, pilot cycles, and the step records behind an
  event another record reports. A low event is never live by default.

The catalog (`ACTION_DEFAULTS`, below) declares each action's importance
and live default when it succeeds, and where one outcome matters more than
the rest, that outcome's own (`outcomes`: a front decision that `fed`, a
feeder pass that `submitted`), and where a record's flag sets it apart,
the flag's own (`flags`: a rule proposer's `proposal_created` carries
`rule` and is low and not live, AI_PROPOSALS.md; a SysConfig key seeded at
its code default on first read is a `sysconfig_edit` carrying `autoseed`,
low and not live). A failure (an `error`, `timeout`, `partial`
or `unrecorded` outcome, or a record at ERROR) is `high` and live, a
maintenance pass's failure `normal`. A testbed action (`testbed`:
`workflow_execution_completed`) is not production work: every outcome
takes its declaration, low and not live, so a failed testbed run stays
off epicprod-live; the nightly testbed heartbeat reaches its operator by
its own subscription (NOTICE_ROUTING.md). These are set at the write, whoever
writes the record (the web tier, the MCP tools, the cron runners, the ops
agent's REST posts): `AppLog.save` applies `epicprod_logging.publication`,
so a call site's own values are not consulted for a catalogued action
beyond the flags its declaration names. An
action missing from the catalog keeps its call site's values and is logged
as uncatalogued. Over the seven days before the rule, 68 records would have
been `high` (37 guard pauses, the rest failures and findings) against more
than 1,500 declared so.

**`live`** — a special category: "interesting to some humans, now." Each
event declares a `live_default` recommendation; the effective decision is the
`epicprod_live_policy` override registry in SysConfig — the runtime attention
knob, flipped per action on the [live-policy page](#consuming-the-stream)
without a deploy. The two axes are genuinely independent: a low-sublevel
action can be temporarily fascinating (force it live while you watch), and a
high-sublevel bulk operation can be force-quieted while it floods through.

A **channel** applies an importance threshold to live events.
`live_stream_q(min_sublevel)` in `monitor_app/epicprod_logging.py` supplies
the live-view filter; the Mattermost subscription uses equivalent axes and
the channel-specific selection described below. Current and planned channels:

| channel | filter | status |
|---|---|---|
| Logs page live view | live, all sublevels | operating |
| Mattermost `#epicprod-live` | live, `normal`+ | operating (publisher below) |
| Hourly/daily email digest | live, `high` (+ ERROR) | planned |
| RSS | live, `normal`+ | planned |

## Recording actions (developers)

Every state-changing or operationally significant action records exactly one
record per outcome path. The enqueue-vs-execute rule: log at *execution*, with
the requesting username carried in the message; the web tier logs only
enqueue failures.

In-process (web views, services, MCP tools):

```python
from monitor_app.epicprod_logging import log_epicprod_action

log_epicprod_action(
    'web', 'campaign_set_current',
    subject_type='campaign', subject_key=campaign.name,
    username=request.user.username,
    sublevel='high', live_default=True,
)
```

From the ops agent (out of process — REST twin with identical semantics):

```python
t0 = time.monotonic()
...run the doer...
self._log_action('rucio_sweep', t0, outcome='ok',
                 username=str(m.get('created_by') or ''),
                 sublevel='high', live_default=True,
                 datasets_updated=n)
```

Rules of the road:

1. Declare every new action in `ACTION_DEFAULTS`
   (`monitor_app/epicprod_logging.py`) — the greppable catalog the live-policy
   page reads and the write applies (Publication axes): its importance and
   live default are the record's, by the meaning above. Every declaration carries a
   plain-English `description` — the one-liner answering "what is this
   action", available in the log entry's technical details and on the live-policy page so a
   stream reader is never left guessing what an event was.
2. Timed operations pass the start time; every sweep reports its execution
   time to the log.
3. Failed outcomes log at `level=logging.ERROR` and carry `reason` — an
   `outcome: error` with no why is itself a silent failure. The web and MCP
   tiers put the cause in the message text; the agent's `_log_action` takes
   `reason=` and exposes it in both the record and the message.
   An interrupted storage-door cycle also carries its last flushed probe
   progress: the storage element, catalog door address, probe path and
   current check, together with completed checks. The doer flushes each
   stage before it runs, so a signal or timeout preserves the subject.
   Older failures without that progress explicitly say the door was not
   recorded; a current cached reading is not evidence of a past probe.
4. Requester identity travels in the message (`created_by`, `owner`,
   `requested_by`) and is recorded at execution. Anonymous open-face requests
   record an empty username.
5. The logging call never raises; a failed write is logged and the action
   proceeds.

## Consuming the stream

**Operators.** The Logs page (`/logs/`, Logs > Full log in the epicprod
nav, pre-filtered `?app_name=epicprod`) is the first live channel: the *Live stream* toggle
(`?live=1`, Logs > All live records) shows live events with 30-second
auto-refresh, without the records an operator has cleared (COMP_SNAPSHOT.md,
Live); `hours=N` narrows the list and its filter counts to the last N
hours. The [live-policy page](../src/monitor_app/templates/monitor_app/live_policy.html)
at `/logs/live-policy/` lists every known action with its declared sublevel,
live default, current override, and effective state — overrides editable in
place when signed in, each save itself logged (`live_policy_edit`).

**The Logs page's filters.** A record's user and instance are free text as
the writer gave them. The User and Instance filters group them when the page
reads them (`monitor_app/log_names.py`); the records are unchanged, and a
filter's count is the number of records it lists.

- User: a person, whatever login recorded the action, by the account's full
  name and the System page's `panda_user_equivalences` (a person's name to
  the logins); then AI sessions, Automation (crons, sweeps, watches,
  reporters) and Other, the names that match none of these. A link with a
  login (`?username=wenaus`) selects the person; any other recorded name
  selects its own records exactly.
- Instance: the standing components of the action stream (`COMPONENTS`, to
  which a new component is added), with every other instance under Sessions
  and one-off tools; a testbed agent without the process number its name
  ends in, one entry for all its restarts. A full instance name in a link
  selects that process alone.

**The record page.** `/logs/<id>/` leads with what happened: the record's
title, its one-line message, or the action's name over a longer summary. A
record whose message is only the action's name shows the catalog's
description of the action. The line below gives the time, the person, the
subject, the component and the duration, with links to the person's records,
the subject's page and the component's records; an `ok` outcome and the INFO
level are not shown. Fields follow, each task, job, queue and record number
linked to its page (`monitor_app/log_links.py`). A field the heading already
states is left out, and the counts that are zero share one line. The original
message, source and complete recorded data are under Original record.
Rendering does not change the stored record.

A record of a campaign-plan change (`campaign_plan_convener_set`,
`campaign_plan_set`) lists the plan rows changed, each with its physics
configuration, what was set and a link to its row on the plan
(`pcs/plan_records.py` in swf-epicprod). The values come from the campaign's
recommendation history and plan. A record written before the row labels were
recorded (2026-12-18) is matched to the save by its time, and its rows are
listed only when their number agrees with the record's count.

**Curated view.** The dashboard's epicprod-live title and Logs >
epicprod-live in the epicprod nav open `/logs/epicprod-live/`: the live
stream's last 24 hours (`?hours=N`, at most a week) as a reader wants them, in six groups, one line per event,
newest first in each, with who and why (Torre Wenaus, 2026-10-28, asking
for considered curation in place of the raw list). The groups, in
`monitor_app/live_curated.py`:

- Problems: warnings and errors, one line per subject (the newest, as the
  dashboard's panel keeps them), with how often it recurred and whether it
  has since recovered, ended or been answered;
- Findings and decisions: findings, settings, core limits, trials,
  priorities and every other action no rule names, until it is given its
  place;
- Task operations: submissions, pauses, resumes, finishes and moves, with
  who and why from the operation record (`PandaTaskOperation`: the front's
  task guard and its trip, the front's idle move, a person and their
  reason), an operation's pending and final records shown once, a task's
  moves on one line;
- Feeds: work released to a site by the front or a site's own feeder;
- Node guard: nodes newly excluded;
- Assessments: registrations, with their verdicts.

Left out, and counted on the page: machinery (the maintenance passes,
routine imports and sweeps, pilot cycles, segfault bookkeeping, the EVGEN
intake's own steps), the steps behind an event another line reports (the
idle move behind a Move, the guard's pause request behind a Pause), and
OSG's routine fair-share hold. The page links to the
live stream view, which lists every record not cleared.

**Physics view.** Logs > physics-live (`/logs/physics-live/`) reads the
same epicprod action records independently of the operations live policy.
The page selects successful actions by their scientific content
(`monitor_app/physics_live.py`). This includes request reviews and
nonempty Rucio arrivals even when they carry `live_default=false`.
Changing the live policy leaves the physics view unchanged. The window
defaults to 24 hours and accepts `hours` from 1 through 168.

The Recommendation bar selects the latest recommendation in the
window for each campaign, working group and physics configuration. A
later clear supersedes an earlier choice. Campaign decisions have their
own rows. Both use the same PCS history lookup and configuration links
as the record page. A save with incomplete history retains a link to
the original record. Requests carry their PCS descriptions and link to
the request list. Group or requestor shows an email address through
the @, for example `ana@`. Arrivals report files registered
by location. The time is the sweep's log time. A file count alone cannot
establish sample completion. The timestamp on every row opens its source.
The production dashboard's physics-live panel counts the last week's lines
by day and group ([PROD_DASHBOARD.md](PROD_DASHBOARD.md)). Its links add
`day=YYYY-MM-DD`, which shows that ET day alone; either window button
returns to the whole window.

**Mattermost.** The `#epicprod-live` channel is fed by the publisher
(`manage.py publish_epicprod_live`, systemd unit `swf-epicprod-live`) — a
polling tailer that posts one compact message per live event: timestamp,
action, subject, component, outcome, failure reason, duration, and a link
to the log record. Assessment registrations instead use the report title as
a direct link to its dedicated epicprod page, followed only by cadence,
campaign, verdict, and record link; the report body is never copied into the
channel. It posts as the dedicated `epicprod` bot account
(`EPICPROD_LIVE_TOKEN`, falling back to the DISpatcher token until set);
plain channel posts never wake DISpatcher. To follow up on an event, @mention
DISpatcher in a thread under the event post — the post carries everything
the bot needs to pull the full record and drill into the subject. The
publisher re-reads its SysConfig knobs every cycle (`epicprod_live_channel`,
`epicprod_live_poll_seconds`), so channel rename and cadence are UI
adjustments, no deploy. The importance threshold belongs to the notice
subscription; `epicprod_live_min_sublevel` is retired. Channel-specific
selection suppresses routine automated successes, zero-progress stash
drains, shadow suggestions and repeated identical failures; first failures,
changed causes and recoveries remain visible. The full action log and other
subscribers retain every record. The publication and required
finding/resolution-reporting discipline is in
[NOTICE_ROUTING.md](NOTICE_ROUTING.md#human-channel-publication-policy). A
per-cycle post cap (20) guards against floods; overflow is posted as a
counted summary line, never silently dropped.

**LLMs and bots.** `epicprod_list_actions` is the purpose-built MCP tool —
prefer `summarize=True` (counts by action with ok/error split and duration
statistics) for reporting and assessment; filters on action, instance,
subject, username, outcome, and time window for drill-down. `swf_list_logs
(app_name='epicprod')` returns raw records. Raw listings apply an importance
floor of `normal` by default so routine low-importance mechanics do not
drown the real actions; the excluded records are reported as a count
(`excluded_below_floor`), the floor lifts automatically for
action/subject/outcome drill-downs and summaries, and `min_sublevel` sets it
explicitly. Tool ergonomics are sized for the
smallest consumer (the bot runs a small model): summarize-first, prescriptive
docstrings.

**Alarms and reports (next).** The stream is the data source for the
catalog-sync freshness alarm and the payload-fetch rate alarm, and the
what-happened section of the automated daily/weekly reports. The
born-vs-adopted task ratio (`created_by='association_sweep'` marks adopted
tasks) is the standing migration metric.

## Scheduled automation on the stream

The nightly `catalog_sync` (cron 02:47 → `enqueue-ops-message.py` → ops
agent) chains: questionnaire import → association sweep
with auto-intake of direct group.EIC submissions → Rucio output snapshot →
EVGEN assimilation → questionnaire automatch (new matches are live
`questionnaire_match_found` events) → questionnaire match cache → progress
refresh. Each step logs
its own record with duration; the chain logs a summary record — the
catalog-freshness timestamp. Measured 2026-07-05: csv 8 s, association sweep
2.3 s (14-day window), Rucio snapshot 36 s, EVGEN 16 s, match 2 s, progress
5 s. Runbook: [EPICPROD_OPS.md](https://github.com/BNLNPPS/swf-epicprod/blob/main/docs/EPICPROD_OPS.md#nightly-catalog-sync).

## Retention

The log table (`swf_applog`) keeps every record, of every application and
level, for 90 days. `scripts/applog-retention.py` deletes older rows
nightly at 04:50 ET from the deployment account's cron, in batches of
50,000 rows so the table is never locked for long, and writes the row
counts before and after to
`/opt/swf-monitor/shared/logs/applog-retention.log`. The 90-day window is
the script's default; `--error-days` gives ERROR and CRITICAL rows a
longer one, and `--dry-run` counts the rows a run would delete. On 18
November 2026, under the earlier 30-day window, the table held 2.09
million rows in 1.4 GB, 111,000 of them action records and most of the
rest agent logs.

The platform's other records keep the same 90 days (set 2026-11-18): the
batch-layer records ([ERROR_ATTRIBUTION.md](ERROR_ATTRIBUTION.md)), the
capcom notice buffer ([API_REFERENCE.md](API_REFERENCE.md)), and, in
swf-epicprod, the harvester stdout copies and the payload-log cache
([EPICPROD_OPS.md](https://github.com/BNLNPPS/swf-epicprod/blob/main/docs/EPICPROD_OPS.md))
and the sandbox keepalive that keeps finished tasks retryable
([EPICPROD_RETRIES.md](https://github.com/BNLNPPS/swf-epicprod/blob/main/docs/EPICPROD_RETRIES.md)).
Two schedules differ by design: Event Service range rows in the PanDA
database are deleted three days after their task ends
([ES_EVENT_CLEANUP.md](https://github.com/BNLNPPS/swf-epicprod/blob/main/docs/ES_EVENT_CLEANUP.md)),
and the database backups keep nightly dumps 14 days and first-of-month
dumps 400 days ([PRODUCTION_DEPLOYMENT.md](PRODUCTION_DEPLOYMENT.md)).

## SysConfig

`SysConfig` (`swf_sys_config`) is the single-record JSON document of
operator-set configuration — live policy overrides, channel settings
(`epicprod_live_channel`, `epicprod_live_poll_seconds`), sweep knobs
(`questionnaire_csv_url`) —
viewable and editable at the bottom of the System page. Convention: no
hidden knobs — every key a component reads from SysConfig is present in the
document, at its code default when never overridden, so the System page is
the complete inventory of what is adjustable. The construct
`get_config().get(key, default)` is forbidden: an unset value silently
becoming a hidden code default is a silent failure. Reads go through
`SysConfig.get_setting(key, default)`, which seeds a missing key into the
document (logged as a `sysconfig_edit` action) and returns it; an explicitly
set but unusable value is logged by the reader, never silently replaced. The live policy additionally carries an explicit
`endpoints_update: live` override, although live is that action's default,
as the worked example of an override entry. It is distinct from `PersistentState`, which is
machine-maintained state (counters, run numbers) and not for human editing.
All system configuration lives in the database and is adjustable through the
UI without deploys; SysConfig edits are themselves live actions in the stream.
