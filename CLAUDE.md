# swf-monitor

Start from the SWF workspace guide, `../swf-testbed/CLAUDE.md`
(<https://github.com/BNLNPPS/swf-testbed/blob/main/CLAUDE.md>): the
system, the workspace, how to work, production and collaboration. This
file adds what is particular to swf-monitor, the platform's monitor, web
and database services: the Django web app, REST API, MCP server, and the
platform machinery (action stream, SysConfig, alarms, SSE relay), hosting
the production applications installed from `swf-epicprod` and running
the production operations agent. It is a core repository, developed on
the current `infra/baseline-vNN` branch with swf-testbed and
swf-common-lib. This file is the repository's doc index and carries the
one pattern every designer and implementer holds in mind; its documents
carry the implementation detail beneath the WFMS documentation
(<https://epic-wfms-docs.readthedocs.io>).

## Key pattern — credentialed async action with live browser push

The system is a live, automated, responsive production system. The standard way
to add a credentialed, slow, or hang-prone capability is the prod-ops agent
pattern — not a poller, not a blocking request, and never a credential in the web
tier:

> a new `_handle_<msg_type>` + a `run_in_background` doer (the agent holds the
> Rucio / PanDA / xrootd credentials) + a completion event on `/topic/epictopic` +
> an `EventSource` on the triggering page → the action fires server-side and the
> result is pushed to the browser the instant it is done — internally, and (via
> the swf-remote streaming proxy) to remote collaborators.

Worked examples: payload-log fetch and PanDA submit. Read before designing any
production-ops feature: **`swf-epicprod/docs/EPICPROD_OPS_AGENT.md`** (the
agent and the pattern) and **`docs/SSE_PUSH.md`** (the browser push).

## swf-remote tunnel flag

swf-monitor templates receive `is_tunnel` from
`monitor_app.middleware.tunnel_context`. It is true for localhost requests from
the swf-remote SSH tunnel and false for direct `pandaserver02` browser access.
Use this flag for conditional template behavior that must differ on the external
proxy face, such as disabling page-view POST controls that are only supported on
`pandaserver02`. Do not infer tunnel/proxy mode from URL strings or implement
HTML rewrites in `swf-remote` when `is_tunnel` can express the condition in the
swf-monitor template.

## corun-ai naming

The backing AI/document service is `corun-ai`. Do not write `CORUN` as a product
or system name in prose, UI text, reports, MCP descriptions, logs, or commit
messages. Existing compatibility names such as `CORUN_BASE_URL`,
`CORUN_API_TOKEN`, and `corun_page_group_ids` are config/schema identifiers only.

## Doc index (`docs/`)

The epicprod/PCS documentation set lives in `swf-epicprod/docs/` — see the
index there (README and `ARCHITECTURE_MAP.md`); permanent stubs remain at
the old paths here. This repo's docs cover the platform services:

- `ACTION_STREAM.md` — the action stream: structured action logging (sublevel/live axes, SysConfig live policy), live view, retrieval for LLMs (renamed from `EPICPROD_ACTION_STREAM.md`; the stream machinery is platform).
- `AI_PROPOSALS.md` — AI proposals: LLM proposes, human approves, deterministic execution; record-resident v1, origin-stamped events, the `.ai-attr` UI convention.
- `SSE_PUSH.md` — browser push of agent action completion (design).
- `SSE_RELAY.md` — the ActiveMQ → remote SSE relay this builds on.
- `EXTERNAL_ACCESS.md` — the swf-remote proxy contract, including write-action trigger rules.
- `TEAMCOMMS.md` — embedded TeamComms, devcloud authentication, request binding, identity and stream revalidation.
- `WHATS_NEW.md` — the What's new page under Help: developments as versioned entry-store items with tags, importance, comments and votes; an LLM session adds the item for a change it ships, as part of the task (no proposal, no approval); MCP list, get, add and edit tools.
- `USER_VIEW.md` — the user view: the reduced epicprod face behind the universal `user_view` parameter, its nav and conventions, and how a page tailors itself.
- `SYSTEM_STATUS.md` — cached system status record and page.
- `COMP_SNAPSHOT.md` — the comp snapshot: the computing centre room's live record (`swf_comp_snapshot`, `panda/comp/snapshot.json`).
- `PROD_DASHBOARD.md` — the production dashboard for collaborators, fed by the comp snapshot, the room as its proving ground (plan).
- `SNAPPER.md`, `SNAPPER_ERRORS.md`, `SNAPPER_PLATFORM.md`, `SNAPPER_STORAGE.md`, `SNAPPER_CATALOG.md`, `PANDA_SERVER_REPORTER.md` — Snapper operations in SWF; the error-state component and errors view; the platform-health component, Platform view, and the pandaserver01 reporter; the Storage view over the storage record; the JLab Rucio catalog component and Catalog view. All four are in production.
- `ERROR_ATTRIBUTION.md` — correcting unreliable PanDA error labels at a single service root: rule lifetimes, evidence grades, representative-job digs, payload/pilot channels.
- `CACHED_PRODUCTS.md` — uniform long-build caching: serve stored, rebuild behind, Update button; use this, never a new hand-rolled cache.
- `COMPUTE_EFFICIENCY.md` — retained successful-job core-hour history, site heatmap and month/week trends, and scheduled refresh.
- `EVENT_SERVICE_PLOTS.md` — task and job core timelines from finished reports and timestamped harness snapshots.
- `INCLUSIVE_FILTER.md` — the two house facet filters: the inclusive filter (a checklist per facet, ticked values of a facet alternatives and facets narrowing each other, the selection as chips, one URL key `f`) for views that assemble a set, and the narrowing filter (one parameter per facet, the intersection, every bar counted within the selection) for the operations views; pages switch to them one at a time.
- `PRODUCTION_DEPLOYMENT.md` — deploying swf-monitor.
- `SCRIPTS.md` — the standalone scripts in `scripts/`: the Django header, arguments, stderr progress and the JSON summary line, the action record, and how to run one by hand.
- `API_REFERENCE.md` — REST API surface.
- `MCP.md`, `MCP_TOOL_REFERENCE.md`, `MCP_CLIENTS.md`, `PANDA_BOT.md` — MCP server overview, tool catalog, client setup, and the DISpatcher Mattermost bot (MCP client).
- `alarms.md`, `ALARM_QUEUE.md` — the alarm engine; the alarm queue design: lifecycle transitions, per-subscriber feeds with read state, automated response (design).
- `PINGS.md` — pings: dated obligations at severity ping in the alarm system, entered by hand or by AI proposal, overdue becomes alarm, cleared on fulfilment (design).
- `NOTICE_ROUTING.md` — notice routing: named incidents matched to self-registered subscribers and delivered per subscriber, so emitting code declares the incident and never names a recipient.
- `WRANGLER_AGENT.md` — the wrangler agent: BaseAgent identity with a wrangle-ai work loop (durable bullpen, Postgres bell), the LLM-doer executor beside the production ops agent; first handler is the alarm responder (design).
- `SETUP_GUIDE.md`, `TEST_SYSTEM.md`, `POSTGRES_MCP.md` — setup, tests, Postgres MCP.
- `FASTMON_FILES.md`, `TFSLICE.md` — testbed fast-monitoring docs.

## Editing discipline (AI sessions)

Material production findings and resolutions must be reported in
`epicprod-live`, with affected scope, current status and supporting evidence.
Private dialog, LLM messages and commits are not substitutes. Follow
`docs/NOTICE_ROUTING.md` (Findings and resolutions); this is forward-only,
not a requirement to backfill historical investigations.

- The app is served under the `/swf-monitor/` script prefix, which exists
  only in request context. Never bake `reverse()` output into values built
  outside a request — cached products, background threads, shell probes,
  agents — the path comes out prefix-less and dead. Store query strings or
  names; resolve the path at render time (`{% url %}`).
- Templates and HTML are edited with precision edits (the Edit tool), never
  stream editors (`sed`/`awk`) — a regex that clips one attribute quote
  renders as a silently truncated page.
- Before every commit: `bash scripts/pre-commit-checks.sh` — compiles
  changed `.py`, one Django system check, lints changed templates; under
  ten seconds, and it encodes the manage.py/venv invocation so no session
  rediscovers it.
- After any deploy that touched templates: smoke-check the affected page's
  content (fetch and confirm a marker below the changed region), not just
  the deploy's HTTP 200 health check.
- Any new or edited doc gets a separate re-read at doc voice before the
  commit — dialog phrasings leak into docs under momentum.

## Button roles

One role → one treatment, everywhere (all `btn-sm`, solid variants):

| Role | Class | Examples |
|---|---|---|
| Constructive: create / save / new / import / match | `btn-primary` | Save, New Task, Import |
| Object verbs on existing items: edit / copy | `btn-dark-green` | Edit, Copy |
| Consequential commits: submit / lock / publish / approve-and-execute | `btn-success` | Submit to PanDA, Lock, Publish, Approve |
| Suggestion adoption (yellow suggestion bars only) | `btn-warning btn-apply` | Apply |
| Destructive: delete | `btn-danger` | Delete |
| Neutral dismiss / utility: cancel / clear / open-close all | `btn-secondary` | Cancel, Clear |
| Stateful toggles ONLY (fill = on/off) | `btn-outline-*` | Catalog/Progress switch |

Outline is never the default reflex — anything that acts is solid, colored
by role.

## House UI helpers (base template)

Shared page utilities live at the bottom of `src/templates/base.html` and
are available on every page. Use these — never reimplement them in a
page template:

- **Relative time**: give any element
  `data-relative-time="<ISO timestamp>"` and its text renders and ticks
  every second as `just now` / `Ns ago` / `Nm ago` / `Nh ago` / `Nd ago`
  (`window.swfFormatElapsed` is the formatter). Optional
  `data-relative-time-interval="<seconds>"` slows that element's redraw
  to every N seconds.
- **Poll gate**: `window.swfPollGate.attended()` reports whether the page
  is attended — visible, and either its window holds focus or it was
  interacted with within five minutes — and
  `swfPollGate.onReturn(fn)` registers a catch-up callback for when
  attention returns. Gate every recurring client-side fetch on it;
  `document.hidden` alone is not sufficient, because the frontmost tab
  of an unfocused window reports itself visible and polls forever.
- **Dialogs**: `swfDialog.alert`, `.confirm`, `.prompt` and `.form`
  draw the one in-page dialog and return a Promise (usage at its
  definition in the base template). A button or link that asks first
  carries `data-swf-confirm="message"`. One whose page takes seconds to
  arrive carries `data-swf-busy="message"`: the message and a spinner
  take its place until then. `scripts/check_page_scripts.py`
  compiles the page scripts.
- **Editor fit**: `swfFitEditor(el)` (or class `swf-fit-editor` on the
  textarea) grows an in-page document editor to the visible window.
- **AI attribution**: `.ai-attr` / `.ai-attr-text` (purple-on-lavender
  chip) and `.ai-fill` (lavender container) mark AI-origin content; the
  classes are defined in the base template's style block.
- **Page tabs**: `.swf-page-tabs` renders first-class page views as an
  underlined tab row. Every tab is an ordinary server-routed link whose URL
  contains the selected view state; do not use hidden Bootstrap panels,
  client-only state, or a remembered preference for these tabs.
- **Update-button feedback**: class `swf-update-btn` on a cached-product
  Update link shows `Updating...` while its navigation is in flight,
  restoring on pageshow and by a 20 s timeout so the label never sticks.
- **Sortable tables**: DataTables is loaded globally in `base.html`
  and is the house table widget. Big list pages use the
  `_datatable_base` / `_datatable_dynamic_base` templates (ajax);
  static server-rendered tables get class `swf-sortable`, which the
  base template initializes as a chrome-free DataTable (sort headers
  only, no paging/search). Table columns are sortable by default
  everywhere; a non-sortable table is the special case and needs
  Torre's say-so. Static tables use the house table classes
  (`table table-striped table-bordered table-sm align-middle w-auto`).
- **Latching and pinned tables**: DataTables and `swf-sortable` tables use
  the adaptive house table frame; class `swf-latch-head` opts in any other
  table. A table that fits the page keeps window scrolling and latches its
  header beneath the nav bar. A table wider than the page gets a fitted
  two-axis scroll region, with its header pinned at the region top and its
  first two columns pinned left. Set `data-swf-pin-columns="0"` or `"1"`
  only when two pinned columns are unsuitable for a particular table. Do
  not add an outer overflow wrapper; the house helper owns overflow.
- **Status cells**: state values render with the BigMon fill classes
  via `{% load swf_fmt %}` and
  `<td class="{{ value|state_class }}">{{ value }}</td>` (or
  `task_badge`/`job_badge` for badge form). Never a bare status cell.
- **Short names**: a concise setting (the computing-centre floor, board
  lines, compact tables, titles) shows a site, queue or resource name
  through the one filter, `{{ name|short }}` in templates or
  `monitor_app.short_names.short_name` in code (ComputeCanada-Fir reads
  Fir). A new abbreviation is added there, never in a page or view.
- **Names and fields**: do not wrap human-facing names, identifiers, field
  paths, policies, publishers, or resolvers in `<code>`. The active theme
  renders code text red, which signals an error. Use a descriptive title and,
  when needed, a plain muted label such as “Internal name: health”.

## Deploy

Maintainers deploy on the production host (pandaserver02):
`sudo bash deploy-swf-monitor.sh --wait branch <current infra/baseline-vNN>` — pulls
from git, so commit + push first. Run it in the foreground. `--wait` restarts the
production agent only when its work in flight is done (25 minutes at most); leave
it out only for an urgent deploy.

The standard script creates an isolated release copy; “cloning” in its output
does not mean it is changing the shared development checkout. Before running
it, inspect every local package tree it freezes into the release, including
swf-epicprod, snapper-ai, site-canary, and swf-common-lib, so another session's
uncommitted work is not shipped.

For UI/template/view-only or MCP-tool-only changes, prefer the fast in-place
sync: `sudo ./deploy-lightweight-ui-mcp.sh --ui` and/or `--mcp` (add
`--static` when assets changed). A Python change under either switch updates
and restarts both the web app and the MCP service. Use the full deploy
whenever migrations, requirements, Apache config, systemd units, ops-agent
code, or bot code are involved. Commit first either way.
