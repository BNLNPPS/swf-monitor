# Notice Routing

Notice routing extends the action stream ([ACTION_STREAM.md](ACTION_STREAM.md))
with subscriptions: named incidents matched to autonomously registered
subscribers and delivered per subscriber. The emitting code declares only the
incident; it never names a recipient. Consumers — external systems like personal
feed aggregators, and delivery plugins like the Mattermost publisher —
register their own interest and receive matching incidents through their chosen
delivery mode.

The design separates three concerns that today are partially fused:

- **Incidents** — what happened, recorded once, named.
- **Subscriptions** — who wants what, registered by the consumer.
- **Delivery** — how a matched incident reaches each subscriber.

[![Notification system](notice_routing.svg)](https://raw.githubusercontent.com/BNLNPPS/swf-monitor/main/docs/notice_routing.svg)

## Incidents

The action stream is the incident source. The `action` identifier is the incident
name; the record's structured fields (`subject_type`, `subject_key`,
`subject_label`, `outcome`, `namespace`, free keys) are its attributes.
`subject_key` remains the canonical machine identity; `subject_label` may
provide its human-readable presentation. `ACTION_DEFAULTS` is the incident-name
catalog. Emission sites change nothing: recording an action is publishing an
incident.

Routing operates on the structured action space across logging namespaces
(`app_name`), independent of the `sublevel` and `live` axes — those govern
the built-in human channels (live page, `#epicprod-live`, digests), while
subscriptions are the extension mechanism for systems. A subscription may
filter on importance, but a low-importance mechanical incident is fully
subscribable.

## Subscriptions

A `NoticeSubscription` row: subscriber name, incident name (exact or trailing
wildcard; the API field is `event`), attribute filters (equality matches over the record's structured
fields; a list-valued filter means membership, so one subscription covers a
value set such as `{"operation": ["pause", "resume"]}`), delivery mode,
enabled flag, creator. Two reserved filter keys reach beyond the incident's
own attributes: `app_name` matches the record's logging namespace, and
`live` matches the incident's effective live state — the runtime live-policy
override where one exists, else the record's `live_default` — so the live
stream is selectable as a subscription. Token-authed CRUD at
`/api/notices/subscriptions/`, so a third-party system registers and
maintains its own subscriptions without swf code changes. Subscription
changes are themselves logged actions.

## Delivery

Two modes, chosen per subscription:

- **Buffered pull** — the router writes one notice row tagged with the
  subscriber name; the subscriber drains its buffer over REST from its own
  side. This generalizes the existing Capcom store (`CapcomNotice` gains the
  subscriber tag; the existing drain endpoint and retention behavior carry
  over), and preserves the external-consumer boundary: swf buffers locally
  and holds no credential into any external system.
- **Push plugin** — the router hands the incident to a named in-process plugin:
  the subscription's delivery value is the plugin name, resolved in the
  registry in `monitor_app/notice_plugins.py`. Push delivery is
  at-most-once — a delivery failure is logged and the pass continues, so a
  push outage never stalls buffered-pull delivery; the incident remains on the
  log record page. The `#epicprod-live` Mattermost publisher is the first
  plugin (`mattermost-live`); each plugin's settings live in SysConfig.
  The `notify-llm` plugin puts important alarms in front of the AI sessions
  working on the production host: each matched incident becomes one TJAI
  peer message to the SysConfig `notify_llm_resource` group (default
  `host:swf-testbed`, every session there), which the sessions' inbox
  receivers wake on. Its subscriptions are `ai-sessions ← live_watch` (about
  four alarms a day) and `ai-sessions ← front_regulator_unverified` (the
  pressure front's regulator gate holding every fed queue), both filtered
  `{"app_name": "epicprod", "severity": "alarm"}`.
  It exists because the live watch's alarm of 2026-10-29 00:29 ET, a
  close-out defect holding four Google Event Service jobs open, reached only
  the operator's Capcom feed and no working session saw it for hours.

Notice composition from the incident is deterministic: the title is the live
screen's (`live_notices.board_text`, COMP_SNAPSHOT.md, Live), what happened and
to what, never the action's name alone (Torre Wenaus, 2026-10-29): an assessment
reads by its verdict and its narration's first sentence (`Live watch alarm:
BNL-XRD read-handshake failures remained unresolved ...`); a task pause or
resume keeps `pause: <subject>`, the form Capcom files those notices by;
detail from `narration`/`reason`/`summary` where present, URL to
the log record, severity from the outcome, dedup key from the record id.
Composition belongs to the router, not to emitters or subscribers. Incidents
may carry `severity` (how bad — e.g. an assessment verdict) and `url`
(where to look — a subject page rather than the log record) as ordinary
attributes; the router honors them and absolutizes a path-form `url` onto
the external face.

The router is a stream tailer — the proven publisher pattern: a single
polling service that matches each new record against enabled subscriptions
and performs deliveries, with per-cycle caps and counted overflow, never
silent drops. Emission stays pure and never blocks or fails on delivery
problems.

## Workflow completion incidents

Workflow execution status changes arrive by plain REST update and record no
action today. The execution update path gains a terminal-transition incident:
when status reaches `completed` or `failed`, it logs
`workflow_execution_completed` (namespace, execution id, status, elapsed,
and a `notice` attribute carried from the execution's parameters).
`testbed run --notice` (equivalently a `testbed.toml` key) stamps the run.

The first use is the nightly testbed heartbeat: the overnight cron run
carries the stamp, and a subscription (subscriber `capcom`, incident
`workflow_execution_completed`, filter `notice=true`) delivers exactly one
notice per overnight run into the operator's feed — one notice for each
day the testbed ran, with warning severity on failure.

## Migration

The direct Capcom posters (ops-agent pause/resume terminal notices, the
assessment and delivery-daily notices) emit matching stream incidents carrying
the needed fields; each is a subscription and its bespoke posting code is
retired. The subscriptions replacing them: `panda_task_operation` with
`operation` in pause/resume (single and bulk, terminal outcomes only —
the incidents carry the human count line as `summary` and the task page as
`url`); `assessment_register` filtered to the scheduled kinds (narration,
verdict severity, report url); `assessment_enforce` filtered to error
outcomes (salvage and quarantine, floor-verdict severity); and
`delivery_daily_rebuild` (newest-day arrivals as `summary`, the campaign
view as `url`). The `/api/capcom/notices/ingest/` endpoint remains for
genuinely external posters. The Mattermost publisher's incident selection
(live + importance threshold) is the `epicprod-live` subscription — incident
`*`, filters `{"app_name": "epicprod", "live": true, "sublevel": ["high",
"normal"]}`, delivery `mattermost-live`; its formatting is unchanged. The
importance threshold is the subscription's `sublevel` list, edited over
REST; the `epicprod_live_min_sublevel` SysConfig knob is retired. The
channel name (`epicprod_live_channel`) and poll cadence
(`epicprod_live_poll_seconds`) remain SysConfig knobs.

## Human-channel publication policy

`epicprod-live` is the production findings and resolution channel, not a
mirror of operational logging. The Mattermost delivery applies
`monitor_app/live_notices.py` after recording and before subscription matching.
Other subscribers and the complete action log are unchanged.

- Live is tuned to what operations must notice (Torre Wenaus, 2026-12-22:
  "in-your-face importance for ops. sometimes info, always error. often
  warn"). Routine INFO stays off it: the front's releases and the task
  submissions that follow them are recorded and not live; one that fails is.
- Routine successful automated imports, catalog refreshes, sweeps and crash
  maintenance stay quiet. New imports, associations, crashes, traces and
  queued studies remain visible when the record reports actual changes;
  idempotently rewritten row counts alone are not a change.
- Automated maintenance passes (`MAINTENANCE` in `live_notices.py`: stash
  drain, storage sweep, log rescue, the registrar, the ES close-out cycle and
  the other drains, captures, ingests and refreshes) stay quiet, failures and
  recoveries included. Their outcomes remain in the action log and the alarm
  system; a live-policy override still publishes one.
- Shadow node-guard suggestions and expiries into half open stay quiet;
  actual exclusions remain visible.
- Storage-door verdicts, Jev searches and new What's new items
  (`OFF_CHANNEL` in `live_notices.py`) stay off the channel, failures
  included, whoever requested them: the live watch scored them as noise there
  (Torre Wenaus's approval on Poke, 2026-12-06). The action log, the alarms
  and the room's live screen keep them; the task failure guard's pause and
  resume posts stay on the channel.
- Assessments, production arrivals, job closeouts, operator actions and
  substantive findings remain eligible for publication.
- Any other automated failure is published on first observation or when its cause
  changes. Identical repetitions stay quiet. The next successful execution
  publishes a recovery notice, even when ordinary successes are not live.
  Automation is identified by the existing requester convention `cron` or
  a username ending in `_cron`; human-requested actions are not quieted as
  background mechanics.

Outstanding automated failures are stored in the existing `PersistentState`
under `epicprod_live_failures`, with the router position in the same update.
This small delivery state survives publisher restarts; it is not an incident
archive. Selection changes never replay or delete historical posts. A
force-live action override explicitly requests the otherwise quiet events;
force-quiet overrides and subscription filters still apply to recoveries.

### Findings and resolutions

Anyone investigating production, human or AI, must report a material finding
and its eventual resolution in `epicprod-live`. A private dialog, commit,
TJAI coordination message or assessment alone does not complete reporting.
Each report identifies the incident and affected campaign, tasks or endpoint,
states what is known and what remains uncertain, links supporting evidence,
and gives the action or owner. Information the assessments should weigh that
arrives outside the record, by mail, in a draft or in dialog (a site's own
account of a cause, an operator's decision and its reason), is posted the same
way: the assessments read nothing else (Torre Wenaus, 2026-10-28, after the
daily assessment called GREX's registration losses unexplained while GREX's
admins had given their 1 Gb/s uplink as the cause by mail).
A resolution references the original incident,
distinguishes identified cause, implemented fix, deployment and verified
recovery, and states any remaining scope limitation. Report new evidence and
state changes, not every investigative step or routine successful check.

Every post is brief (Torre Wenaus, 2026-10-30: "use BREVITY AND CONCISENESS in
the postings"). The dashboard and the floor are read at a glance. The title
says what happened and to what in under ten words. The detail is one or two
short sentences: the finding, its scope and any open decision with its owner.
Evidence goes in links and record ids, never in prose; leave out mechanism,
chronology and arithmetic. A post gives dates and times, never "ago"
(Torre Wenaus, 2026-12-21). A reason recorded for a pause, a feed switch or a
core limit is shown verbatim as a Production now line (COMP_SNAPSHOT.md,
Report), so it is one short clause:

    Title:  GREX node n388 out of disk, not the site volume
    Detail: All 167 disk failures of 41604 were on n388; the node guard
            excluded it at 02:19 ET. 41604 stays paused (record 7368588).

Daily and weekly assessments must read the channel findings in full for their
reporting interval and reconcile resolution notices with the same incident.
Historical losses remain in the accounting after resolution, but must not be
presented as a currently unresolved cause without evidence. Generated
assessment posts are not independent evidence. An unavailable or incomplete
channel read is a declared assessment limitation, not proof that no resolution
was recorded. The scheduled assessment harness includes the channel read in
its existing evidence bundle. This discipline is forward-only; it requires
neither backfilling old reports nor a separate incident store.

## Delivery sequence

1. The router service, the subscription model and REST, buffered-pull
   delivery on the generalized store, and the workflow-completion incident —
   the nightly heartbeat working end to end.
2. Migration of the direct Capcom posters to subscriptions.
3. The Mattermost publisher as a push plugin.

## Status

Step 1 is deployed (2026-08-11) and verified end to end: the router runs
in the publisher cycle (`monitor_app/notice_router.py`), subscriptions
serve at `/api/notices/subscriptions/`, and the first subscription —
`capcom ← workflow_execution_completed`, filter `notice=true` — delivers
the nightly testbed heartbeat from the stamped `testbed run --notice`
cron run. Step 2 (2026-08-12) migrated the direct Capcom posters to the
four subscriptions listed under Migration and retired their posting code.
Step 3 (2026-08-12) moved the Mattermost publication into the
`mattermost-live` push plugin, selected by the `epicprod-live`
subscription; the `publish_epicprod_live` command is now only the tailer
loop around the routing pass.
