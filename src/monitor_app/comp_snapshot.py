"""The comp snapshot: the computing centre room's live record
(docs/COMP_SNAPSHOT.md).

One builder over the PanDA and swf databases, served as the cached
product ``comp_snapshot:v1`` (docs/CACHED_PRODUCTS.md) by REST at
``panda/comp/snapshot.json`` and by the MCP tool ``swf_comp_snapshot``.
No remote call and no LLM: the build reads tables only. A part that
cannot be read is listed in ``errors`` and left out, never shown as zero.
"""
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo
from urllib.parse import quote, urlencode

from django.db import connections
from django.utils import timezone

from monitor_app.short_names import short_name, short_text
from monitor_app import error_corrections, pilot_supply
from monitor_app.panda.constants import ERROR_COMPONENTS
from monitor_app.panda.queries import INCOMPLETE_REGISTRATION_OUTCOMES
from monitor_app.panda.error_labels import category_label
from monitor_app.snapper_errors import _classify_sql

logger = logging.getLogger(__name__)

PRODUCT_KEY = 'comp_snapshot:v1'
TTL_SECONDS = 60
SCHEMA = 'comp-snapshot/1'
PUBLIC = 'https://epic-devcloud.org/prod'

# The room's site groups, seeded into SysConfig ``comp.sites`` on first
# read so a site is added or regrouped without a deploy. Each site's queues
# and their status are the queue registry's (swf-epicprod
# docs/QUEUE_REGISTRY.md): a status there other than production overrides
# what PanDA says, and a retired queue leaves the room.
DEFAULT_SITES = [
    {'id': 'osg', 'name': 'OSG', 'execute_sites': True},
    {'id': 'grex', 'name': 'GREX'},
    {'id': 'compute-canada', 'name': 'Canada'},
    {'id': 'nersc', 'name': 'Perlmutter'},
    {'id': 'google', 'name': 'Google'},
    {'id': 'jlab', 'name': 'JLab'},
]
INACTIVE_SITE_LABELS = {
    'nersc': 'No allocation',
    'compute-canada': 'Authentication block',
    'jlab': 'Cybersecurity block',
}
# A live site's standing note. None stands now: Perlmutter's nodes show in its
# title row ("1 node x 128 cores", PROD_DASHBOARD.md).
LIVE_SITE_LABELS = {}

# GREX runs eight pilots per Slurm worker (2026-10-20).
from swf_epicprod.regulation import PILOTS_PER_WORKER
from swf_epicprod import perlmutter_production
from swf_epicprod.payload import metric_keys
OSG_SUBMIT_HOST = 'osgsub01'
# The harvester reporters (docs/HARVESTER_REPORTER.md); each record names
# the queues its harvester serves. osgsub01's own key is the OSG submit
# reporter's, which carries the schedd's idle pilots per queue.
from monitor_app.host_reports import HARVESTER_HOSTS as HARVESTER_REPORTS  # noqa: E402
# The reporters run every five minutes; three missed runs make a record stale.
REPORT_STALE_SECONDS = 900
# How old a harvester's job-demand cache may be before its pilot supply is
# in doubt; None where the record cannot carry it (the Perlmutter record is
# built from the PanDA server, which the harvester's cache never reaches).
DEMAND_MAX_AGE_SECONDS = {'osgsub01-harvester': 90, 'perlmutter-harvester': None}
LEVELS = ('grey', 'green', 'amber', 'red')
# The pilot's log stage-out error codes.
LOG_STAGEOUT_CODES = (1137, 1151, 1152)
# The registration outcomes that leave a file owed to JLab Rucio: pending
# (the registrar completes it) and unfinished. ``diverted`` is a clash
# registered under a derived name (swf-epicprod RUCIO_RESILIENCE.md,
# Measure 3), so it is registered.
REGISTRATION_OWED = INCOMPLETE_REGISTRATION_OUTCOMES

# The outcomes of an Event Service close (the harness record's
# ``closes[].outcome``) under which its file is in JLab Rucio.
ES_CLOSE_REGISTERED = ('registered', 'diverted')

# The production output RSE: every production configuration names it as
# OUT_RSE (swf-epicprod RUCIO_FAILOVER_STASH.md).
OUTPUT_RSE = 'BNL-XRD'
# The two laboratories' stores, whose usage and quotas the dashboard adds up
# as science storage (Torre Wenaus, 2026-12-21).
SCIENCE_RSES = ('BNL-XRD', 'EIC-XRD')
# A daily assessment's verdict as a health level (swf-epicprod
# EPICPROD_ASSESSMENTS.md: ok | attention | alarm).
VERDICT_LEVELS = {'ok': 'green', 'attention': 'amber', 'alarm': 'red'}
# The epicprod-live screen: warning and error records, every one the rules
# keep; the panel grows downward (Torre Wenaus, 2026-10-29: "panel should
# show what it is supposed to show. expands down").
LIVE_LEVELS = ('WARNING', 'ERROR', 'CRITICAL')
# The floor's trend plots: twelve hours (Torre, 2026-10-22) in quarter-hour
# bins, fine enough to show a ramp or a dip.
TREND_HOURS = 12
TREND_BIN_MINUTES = 15
# A state sample older than this before a bin end is not the state then: the
# PanDA reading refreshes every five minutes.
TREND_STALE_MINUTES = 15
# The JLab output flow's kept bins, and how many before the newest kept one
# each build reads again (jobs reach the archive shortly after they end).
JLAB_FLOW_KEY = 'jlab_flow:v1'
JLAB_FLOW_REREAD_BINS = 2
JLAB_FLOW_BACKFILL_BINS = 4
# The floor is the control room: live-now records only, the last 12 hours;
# the logs page holds the history (Torre, 2026-10-22).
LIVE_WINDOW_H = 12
# A task Move is normal operation, shown at INFO for this long (SysConfig
# comp.live.move_hours; Torre Wenaus, 2026-10-29: "make it 3hrs").
LIVE_MOVE_HOURS = 3
# An item added to What's new is shown at INFO for this long (SysConfig
# comp.live.whats_new_hours; Torre Wenaus, 2026-10-30: "info level, visible.
# lifetime, what, 12hr?"). The screen's window bounds it.
LIVE_WHATS_NEW_HOURS = 12


def _worst(levels):
    levels = [lv for lv in levels if lv in LEVELS]
    if not levels:
        return 'grey'
    real = [lv for lv in levels if lv != 'grey']
    return max(real, key=LEVELS.index) if real else 'grey'


def _health(parts):
    return {'level': _worst(p['level'] for p in parts.values()), 'parts': parts}


def _part(level, value=None, note=''):
    return {'level': level, 'value': value, 'note': note}


def _activity_part(finished, failed):
    ended = finished + failed
    if ended == 0:
        return _part('grey', 0, 'no jobs ended in the last hour')
    if finished == 0 and failed >= 10:
        level = 'red'
    elif failed * 4 > ended:
        level = 'amber'
    else:
        level = 'green'
    return _part(level, round(failed / ended, 3),
                 f'{finished} finished, {failed} failed in the last hour')


def _fixed_limit(config):
    """Whether harvester applies the queue's nQueueLimitWorker unchanged:
    a launch-limits row whose ratio is unset or zero."""
    ratio = (config or {}).get('n_queue_limit_worker_ratio')
    try:
        return ratio is None or int(ratio) == 0
    except (ValueError, TypeError):
        return False


def effective_waiting_limit(config, applied, now):
    """Use the fixed DB limit or the last applied value carried by the reporter.

    The limit is fixed when no ratio is set or the ratio is zero: harvester
    then applies nQueueLimitWorker as it stands (its db_proxy
    get_worker_limits). The adjuster skips its limit log when the waiting
    queue is already full. Its timestamp records an event, not a heartbeat:
    freshness belongs to the enclosing report, checked separately by
    ``_pilot_supply_part``.
    """
    config = config or {}
    try:
        if _fixed_limit(config):
            return int(config['n_queue_limit_worker'])
    except (KeyError, ValueError, TypeError):
        pass
    try:
        at = datetime.fromisoformat(applied['at'].replace('Z', '+00:00'))
        limit = int(applied['queue_limit'])
        if at <= now and limit >= 0:
            return limit
    except (KeyError, ValueError, TypeError):
        pass
    return None


def _pilot_display(pilots):
    """Resolve the waiting count once while preserving both raw readings."""
    if not isinstance(pilots, dict):
        return pilots
    schedd = pilots.get('waiting_schedd')
    waiting = schedd if schedd is not None else pilots.get('waiting')
    return dict(pilots, waiting_current=waiting,
                waiting_source=('schedd' if schedd is not None else
                                'harvester' if waiting is not None else None))


def _node_ceilings():
    """{queue: the most nodes it may hold}, SysConfig ``comp.node_ceilings``:
    Perlmutter's Event Service queue at six, for a target of five running
    (Torre Wenaus, 2026-12-29)."""
    from monitor_app.models import SysConfig
    value = SysConfig.get_setting('comp.node_ceilings', {'NERSC_Perlmutter_epic_es': 6})
    return value if isinstance(value, dict) else {}


def _worker_limit(cfg, queue):
    """The operator's active worker limit control on ``queue``
    (``pilot.queue.<queue>.worker_limit``), or None."""
    control = cfg.get(f'pilot.queue.{queue}.worker_limit') or {}
    if (isinstance(control, dict) and control.get('active')
            and isinstance(control.get('limit'), int) and control['limit'] > 0):
        return control
    return None


def _clock(iso):
    """A recorded time as a line states it, ``14:05 ET``."""
    return datetime.fromisoformat(iso).astimezone(ZoneInfo('America/New_York')).strftime('%H:%M ET')


def _startable_part(verdict, queued):
    """The part of a queue whose host reports the pilots that can start
    (pilot_supply.judge): red while they are short, amber when the count is
    not known and jobs wait."""
    if verdict['unknown']:
        last = f", last at {_clock(verdict['read_at'])}" if verdict['read_at'] else ''
        return _part('amber' if queued else 'grey', None, f"{verdict['unknown']}{last}")
    startable = verdict['startable']
    if verdict['short']:
        return _part('red', startable, f"{startable} waiting pilots can start, {verdict['due']} due; "
                                       f"short since {_clock(verdict['since'])}")
    return _part('green', startable, f'{startable} waiting pilots can start')


def _pilot_supply_part(p, queued, started_1h, submitted_1h, workers=None, operator_limit=None,
                       startable=None, node_ceiling=None):
    """Whether pilots keep reaching the queue (docs/COMP_SNAPSHOT.md, Pilot
    supply). ``startable`` is pilot_supply's judgment of the waiting pilots
    that can start, for a queue whose host reports them; another queue is
    read from harvester's own count. ``workers`` (running, submitted) is PanDA's
    own worker table, read for a queue no harvester report names. A queue
    whose running slots fill the operator's worker limit is due no pilot:
    the limit is its own line (Torre Wenaus, 2026-10-28, GREX full at its
    300-core limit read red here). ``node_ceiling`` is the queue's recorded
    ceiling (_node_ceilings), used when the report carries no maxWorkers:
    the Perlmutter report reads it from NERSC, and that read can fail."""
    if not p:
        running, submitted = workers or (0, 0)
        if running or submitted:
            return _part('green', submitted, f'no harvester report; PanDA records {running} worker(s) '
                                             f'running and {submitted} submitted')
        return _part('amber' if queued else 'grey', None, 'no harvester report names the queue, '
                                                          'and PanDA records no worker running or submitted')
    age = p.get('report_age_seconds')
    stale_seconds = p.get('report_stale_seconds', REPORT_STALE_SECONDS)
    if age is None or age > stale_seconds:
        return _part('amber' if queued else 'grey', None, f"harvester report {int((age or 0) // 60)} min old")
    if p.get('error'):
        return _part('amber' if queued else 'grey', None, p['error'])
    demand_age = p.get('demand_age_seconds')
    if queued and p.get('demand_max_age_seconds') is not None and (
            demand_age is None or demand_age > p['demand_max_age_seconds']):
        return _part('amber', demand_age, 'job-demand cache missing or stale')
    waiting, limit = p['waiting'], p.get('limit')
    if operator_limit and (p.get('running') or 0) >= operator_limit:
        return _part('green', p['running'], f"{p['running']} of the operator's limit of "
                                           f"{operator_limit} slots running: full, no pilot due")
    try:
        ceiling = int(p.get('max_workers'))
    except (TypeError, ValueError):
        ceiling = None
    if ceiling and (p.get('running') or 0) >= ceiling:
        # harvester starts no worker past its maxWorkers (Perlmutter's node
        # ceiling, NERSC_PERLMUTTER.md), so a full queue is due no pilot
        return _part('green', p['running'], f"{p['running']} of harvester's {ceiling} workers "
                                           f"running: full, no pilot due")
    if not ceiling and node_ceiling and (p.get('running') or 0) >= node_ceiling:
        return _part('green', p['running'], f"{p['running']} of the ceiling of {node_ceiling} nodes "
                                           f"running: full, no pilot due (harvester's own limit not read)")
    if startable is not None:
        return _startable_part(startable, queued)
    if queued and not waiting and not started_1h and not submitted_1h:
        return _part('red', 0, f"{queued} jobs queued, no pilot waiting, submitted "
                               f"or started in the last hour")
    if limit is None:
        return _part('amber' if queued else 'grey', waiting, f"harvester counts {waiting} waiting; the limit "
                                      f"it applies is not reported")
    label = 'last applied limit' if p.get('limit_source') == 'adjuster' else 'limit'
    return _part('green', waiting, f"harvester counts {waiting} waiting (its {label} {limit})")


def _aware(t):
    """A PanDA time (naive UTC) made aware."""
    return timezone.make_aware(t, dt_timezone.utc) if t is not None and timezone.is_naive(t) else t


def _rows(sql, params=()):
    with connections['panda'].cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchall()


# A PanDA task status after which the task delivers nothing more.
TASK_ENDED = ('done', 'finished', 'failed', 'broken', 'aborted', 'exhausted')

# PanDA keeps a job's destinationsite in 36 characters, so a longer
# GLIDEIN_Site arrives cut ('Center for Advanced Research Computi').
PANDA_SITE_CHARS = 36


def _uncut_site(name):
    """An execute site's full name: one PanDA cut at its 36 characters is
    restored from the full names the short-name table knows; any other
    name passes unchanged."""
    from monitor_app.short_names import SHORT_NAMES
    if not name or len(name) != PANDA_SITE_CHARS:
        return name
    full = [n for n in SHORT_NAMES if len(n) > PANDA_SITE_CHARS and n.startswith(name)]
    return full[0] if len(full) == 1 else name


def _task_pcs(tasks):
    """Each PanDA task's physics configuration as PCS records it:
    ``{jeditaskid: (pc label, one-line physics, campaign name)}``, the line
    PCS's summary (process, beams, Q², generator, sample, background,
    requesters).
    ``tasks`` is a set of (jeditaskid, taskname); a task PCS links nowhere
    is found by the composed identity its name carries, and one PCS does
    not know is left out. Local reads only."""
    try:
        from pcs.models import Dataset, PandaTasks
        from pcs.name_tokens import logical_name_from_physical_name
        from pcs.physics_config import summary
    except ImportError:
        return {}
    related = ('campaign', 'physics_config__physics_tag', 'physics_config__background_tag')

    def described(ds):
        return (ds.physics_config.label, summary(ds.physics_config),
                ds.campaign.name if ds.campaign_id else '')
    out = {}
    for link in (PandaTasks.objects.filter(jedi_task_id__in={t for t, _ in tasks})
                 .select_related(*(f'prod_task__dataset__{r}' for r in related))):
        ds = link.prod_task.dataset if link.prod_task.dataset_id else None
        if ds is not None and ds.physics_config_id:
            out[link.jedi_task_id] = described(ds)
    for tid, name in tasks:
        if tid in out:
            continue
        ds = (Dataset.objects.filter(composed_name=logical_name_from_physical_name(name or ''))
              .select_related(*related).first())
        if ds is not None and ds.physics_config_id:
            out[tid] = described(ds)
    return out


def _task_physics(tasks):
    """What each PanDA task simulates, its tags read as physics:
    ``{jeditaskid: one-line physics}`` (_task_pcs)."""
    return {tid: line for tid, (_pc, line, _campaign) in _task_pcs(tasks).items()}


def _physics_label(line):
    """The physics in a row's width: PCS's summary without its tail
    (generator, sample, requesters), the nucleus its beam species already
    names, and the units ('DIS Au197 eAu 9x100 GeV Q² 10–100 · beagle ...'
    -> 'DIS eAu 9x100 Q² 10–100')."""
    import re
    head = (line or '').split(' · ', 1)[0].replace('_', ' ').replace(' GeV', '')
    return re.sub(r'\b[A-Z][a-z]?\d{1,3}\s(?=e[A-Z])', '', head).strip()


def _plan_progress():
    """``(plan, as_of)``: each campaign's delivered and target events per
    physics configuration, ``{(campaign, pc label): {...}}``, from the stored
    completion record (``prod_hub_campaign_completion``) as it stands, never
    built here; and the time of the daily delivery snap its delivered events
    are read from, None without one. Campaigns share configurations, so the
    label alone does not name an entry."""
    from monitor_app.models import CachedProduct
    from snapper_ai.models import SystemSnap
    row = CachedProduct.objects.filter(key='prod_hub_campaign_completion').values('value').first()
    out = {}
    for entry in ((row or {}).get('value') or []):
        for pc in entry.get('pcs') or []:
            if pc.get('pc'):
                out[(entry.get('campaign'), pc['pc'])] = {
                    'target': pc.get('target'), 'delivered_events': pc.get('delivered_events')}
    as_of = (SystemSnap.objects.filter(scope='epicprod', capture_policy='delivery-daily-v1')
             .order_by('-snap_time').values_list('snap_time', flat=True).first())
    return out, as_of


class _Build:
    def __init__(self):
        from monitor_app.panda.census import PANDA_SCHEMA
        self.S = PANDA_SCHEMA
        self.now = timezone.now()
        self.hour_ago = self.now - timedelta(hours=1)
        self.errors = []
        self._es = None

    def part(self, name, fn, fallback=None):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            logger.exception('comp snapshot: %s failed', name)
            self.errors.append({'part': name, 'error': f'{type(exc).__name__}: {exc}'})
            return fallback

    def not_trial(self, column='jeditaskid'):
        """`` AND NOT <trial>``: trials run as production jobs but are not
        production, and no production reading of the room counts them
        (Torre Wenaus, 2026-11-18, after one trial job turned the JLab Rucio
        line red: "trials are not prod"; compute_efficiency.trial_sql)."""
        from monitor_app.compute_efficiency import trial_sql
        return f' AND NOT {trial_sql(column)}'

    def es_closes(self):
        """The Event Service closes registered at JLab in the last two days
        (COMP_SNAPSHOT.md, Storage), read once per build: ``[(ended_at,
        events, queue, jeditaskid)]``. An ES job registers each close as it
        stands, so its job metrics carry no ``payloadRegistration`` mark and
        the payload-report readers never see its output. The closes come
        from the harness records filed with the jobs (``EpicProdJob.data
        ['es_record']``, refreshed every five minutes for running jobs), the
        queue and task from PanDA. A failed read is listed in ``errors[]``
        once and reads as no closes."""
        if self._es is None:
            self._es = self.part('es_closes', self._read_es_closes, [])
        return self._es

    def production_running(self):
        """Production jobs running now, anywhere: the work whose output the
        JLab reading counts (canaries and other trials are not production)."""
        return int(_rows(f'''SELECT COUNT(*) FROM "{self.S}"."jobsactive4"
                             WHERE processingtype = 'epicproduction' AND jobstatus = 'running'
                             {self.not_trial()}''')[0][0])

    def _read_es_closes(self):
        from monitor_app.models import EpicProdJob
        since = self.now - timedelta(days=2)
        closes = ("CASE WHEN jsonb_typeof(j.data -> 'es_record' -> 'record' -> 'closes') = 'array' "
                  "THEN j.data -> 'es_record' -> 'record' -> 'closes' ELSE '[]'::jsonb END")
        # A record is filed after each of its closes, so its row's
        # updated_at bounds the closes it holds.
        sql = f'''SELECT j.pandaid, (c ->> 'ended_at')::float, COALESCE((c ->> 'events')::bigint, 0)
                  FROM "{EpicProdJob._meta.db_table}" j, jsonb_array_elements({closes}) c
                  WHERE j.updated_at >= %s AND c ->> 'outcome' = ANY(%s)
                    AND (c ->> 'ended_at')::float >= %s'''
        with connections['default'].cursor() as cursor:
            cursor.execute(sql, (since, list(ES_CLOSE_REGISTERED), since.timestamp()))
            rows = cursor.fetchall()
        ids = sorted({int(p) for p, _t, _e in rows})
        jobs = {}
        if ids:
            for p, site, tid in _rows(f'''
                    SELECT pandaid, computingsite, jeditaskid FROM "{self.S}"."jobsactive4" WHERE pandaid = ANY(%s)
                    UNION ALL
                    SELECT pandaid, computingsite, jeditaskid FROM "{self.S}"."jobsarchived4" WHERE pandaid = ANY(%s)''',
                                      (ids, ids)):
                jobs[int(p)] = (site or '', int(tid) if tid else None)
        return [(datetime.fromtimestamp(t, dt_timezone.utc), int(events), *jobs.get(int(p), ('', None)))
                for p, t, events in rows]

    # -- readings -------------------------------------------------------

    def ended(self, column, since=None):
        """Production jobs ended in the last hour, or since ``since``, by
        ``column``: counts and core-hours, finished and failed."""
        since = since or self.hour_ago
        out = {}
        sql = f'''
            SELECT {column}, jobstatus, COUNT(*),
                   SUM(GREATEST(COALESCE(corecount, 1), 1)
                       * EXTRACT(EPOCH FROM (endtime - starttime))) / 3600.0
            FROM (
              SELECT {column}, jobstatus, corecount, endtime, starttime FROM "{self.S}"."jobsactive4"
               WHERE endtime >= %s AND processingtype = 'epicproduction'
                 AND jobstatus IN ('finished', 'failed'){self.not_trial()}
              UNION ALL
              SELECT {column}, jobstatus, corecount, endtime, starttime FROM "{self.S}"."jobsarchived4"
               WHERE endtime >= %s AND processingtype = 'epicproduction'
                 AND jobstatus IN ('finished', 'failed'){self.not_trial()}) t
            GROUP BY 1, 2'''
        for key, status, n, core_h in _rows(sql, (since, since)):
            entry = out.setdefault(key or '', {'finished': 0, 'failed': 0,
                                               'finished_core_h': 0.0, 'failed_core_h': 0.0})
            entry[status] = int(n)
            entry[f'{status}_core_h'] = round(float(core_h or 0), 1)
        return out

    def top_failures(self):
        """The last hour's failures per queue by Snapper error category,
        largest first: component x code, the job's first nonzero error
        component in ERROR_COMPONENTS order (SNAPPER_ERRORS.md), labelled
        from the code catalogs and read through the error-correction root
        (ERROR_ATTRIBUTION.md), so a label a rule marks unreliable shows
        its corrected reading. A failed job with no error code in any of
        the seven components reads as such; nothing reads "unattributed"
        (Torre, 2026-10-23: the OSG failures of 41039 and 41040 were DDM
        200, the log-name collision, and the room called them that)."""
        comp_case, code_case, diag_case = _classify_sql()
        fields = ', '.join(f'"{c["code"]}", "{c["diag"]}"' for c in ERROR_COMPONENTS)
        sql = f'''
            SELECT computingsite, component, code, MIN(diag), transexitcode, COUNT(*) FROM (
              SELECT computingsite, transexitcode,
                     CASE {comp_case} ELSE 'none' END AS component,
                     CASE {code_case} ELSE 0 END AS code,
                     CASE {diag_case} ELSE '' END AS diag
                FROM (
                  SELECT computingsite, transexitcode, {fields} FROM "{self.S}"."jobsactive4"
                   WHERE endtime >= %s AND processingtype = 'epicproduction' AND jobstatus = 'failed'{self.not_trial()}
                  UNION ALL
                  SELECT computingsite, transexitcode, {fields} FROM "{self.S}"."jobsarchived4"
                   WHERE endtime >= %s AND processingtype = 'epicproduction' AND jobstatus = 'failed'{self.not_trial()}) j) t
            GROUP BY 1, 2, 3, 5'''
        cats = {}
        for site, component, code, diag, exitcode, n in _rows(sql, (self.hour_ago, self.hour_ago)):
            cat = cats.setdefault((site, component, int(code or 0)),
                                  {'n': 0, 'diag': diag or '', 'exits': {}})
            cat['n'] += int(n)
            if exitcode not in (None, ''):
                cat['exits'][str(exitcode)] = cat['exits'].get(str(exitcode), 0) + int(n)
        out = {}
        for (site, component, code), cat in cats.items():
            if component == 'none':
                label = 'failed with no error code in any component'
            else:
                label = category_label(component, code)
                try:
                    rule = error_corrections.match(component, code, cat['diag'], sites=[site])
                    if rule is not None:
                        label = error_corrections.correction(rule, cat['exits'])['label']
                except Exception as e:  # a correction must never take the room down
                    logger.error('error-correction read failed for %s %s: %s', component, code, e)
            out.setdefault(site, []).append((label, cat['n']))
        for site in out:
            out[site].sort(key=lambda t: -t[1])
        return out

    def production_alarms(self):
        """The active alarm events that concern production: a task's
        failure-rate alarm only when the task is a production task
        (processingtype epicproduction). The failure-rate alarms watch
        every EIC task, a user's included, and the room reports
        production."""
        alarms = _active_alarms()
        ids = {int(m.group(1)) for m in (TASK_ALARM_RE.match(a['title']) for a in alarms) if m}
        types = {}
        if ids:
            sql = f'''SELECT jeditaskid, processingtype FROM "{self.S}"."jedi_tasks"
                      WHERE jeditaskid = ANY(%s)'''
            types = {int(t): p for t, p in _rows(sql, (list(ids),))}
        out = []
        for a in alarms:
            m = TASK_ALARM_RE.match(a['title'])
            if m and types.get(int(m.group(1))) != 'epicproduction':
                continue
            out.append(a)
        return out

    def floor_tasks(self, site_name, alarms, site_of):
        """The task board (COMP_SNAPSHOT.md, Tasks): every production task
        with jobs running, starting or queued at the floor's queues, newest
        first; a task with none there is off the board."""
        from monitor_app.panda.census import (NOT_STARTED, RUNNING,
                                              TASK_TERMINAL_STATUSES,
                                              ungenerated_by_task)
        from pcs.models import Dataset
        from pcs.views import physics_description
        terminal = list(TASK_TERMINAL_STATUSES)
        sql = f'''
            SELECT a.jeditaskid, t.taskname, t.status,
                   COALESCE(t.starttime, t.creationdate),
                   SUM(CASE WHEN a.jobstatus = ANY(%s) THEN 1 ELSE 0 END), COUNT(*),
                   MODE() WITHIN GROUP (ORDER BY a.computingsite),
                   ARRAY_AGG(DISTINCT a.computingsite)
            FROM "{self.S}"."jobsactive4" a
            JOIN "{self.S}"."jedi_tasks" t ON t.jeditaskid = a.jeditaskid
            WHERE a.jobstatus = ANY(%s)
              AND t.processingtype = 'epicproduction'
              AND (t.status IS NULL OR NOT t.status = ANY(%s))
            GROUP BY a.jeditaskid, t.taskname, t.status, t.starttime, t.creationdate'''
        # Every production task in flight is on the board wherever it is
        # placed, by the same rules as any other (Torre Wenaus, 2026-10-22,
        # when two tasks sat on a queue taken off the floor).
        rows = _rows(sql, (list(RUNNING), list(NOT_STARTED + RUNNING), terminal))
        # A task with rows JEDI has not yet made into jobs is on the board
        # though none of its jobs waits or runs now.
        ungenerated = {tid: (queue, n) for tid, (queue, n) in ungenerated_by_task().items()
                       if n > 0}
        to_generate = {tid: n for tid, (_queue, n) in ungenerated.items()}
        waiting = sorted(set(to_generate) - {int(r[0]) for r in rows})
        if waiting:
            sql = f'''
                SELECT jeditaskid, taskname, status, COALESCE(starttime, creationdate),
                       0, 0, site, NULL
                FROM "{self.S}"."jedi_tasks" WHERE jeditaskid = ANY(%s)'''
            rows = list(rows) + list(_rows(sql, (waiting,)))
        ids = [int(r[0]) for r in rows]
        files = {}
        if ids:
            sql = f'''SELECT jeditaskid, SUM(nfiles), SUM(nfilesfinished), SUM(nfilesfailed)
                      FROM "{self.S}"."jedi_datasets"
                      WHERE jeditaskid = ANY(%s) AND masterid IS NULL
                        AND type IN ('input', 'pseudo_input')
                      GROUP BY jeditaskid'''
            files = {int(t): (int(n or 0), int(f or 0), int(x or 0))
                     for t, n, f, x in _rows(sql, (ids,))}
        alarmed = {int(m.group(1)) for m in (TASK_ALARM_RE.match(a['title']) for a in alarms) if m}
        names = {r[1]: re.sub(r'\.try\d+$', '', r[1]) for r in rows}
        datasets = {d.composed_name: d for d in
                    Dataset.objects.filter(composed_name__in=set(names.values()))
                    .select_related('physics_tag', 'evgen_tag')
                    .order_by('composed_name', 'block_num').distinct('composed_name')}
        items = []
        for tid, name, status, at, running, active, queue, queues in sorted(
                rows, key=lambda r: r[3], reverse=True):
            tid, running, active = int(tid), int(running or 0), int(active or 0)
            # The floor's queues the task has jobs at, and the queue of its
            # rows still to generate.
            queues = sorted(set(queues or ())
                            | ({ungenerated[tid][0]} if tid in ungenerated else set()))
            if at is not None and at.tzinfo is None:
                at = at.replace(tzinfo=dt_timezone.utc)  # PanDA stores UTC
            n, done, lost = files.get(tid, (0, 0, 0))
            d = datasets.get(names[name])
            physics = physics_description(d, concise=True) if d else ''
            lost_pct = 100.0 * lost / (done + lost) if done + lost else 0.0
            local = at.astimezone(ZoneInfo('America/New_York')) if at else None
            detail = (' at '.join(x for x in (physics, site_name.get(queue, queue)) if x)
                      + f". {name}, {status} on {short_name(queue)}"
                      + (f" since {local:%m-%d %H:%M} ET" if local else '')
                      + f"; {done:,} of {n:,} files done, {lost:,} lost after retries"
                      + (f" ({lost_pct:.1f}%), in alarm" if tid in alarmed else '') + '.')
            items.append({
                'id': tid, 'at': at.isoformat() if at else None,
                'level': ('red' if tid in alarmed else 'amber' if lost
                          else 'green' if running else 'grey'),
                'title': str(tid), 'name': name,
                'counts': {'ungenerated': to_generate.get(tid, 0),
                           'queued': active - running, 'running': running,
                           'finished': done, 'failed': lost},
                'detail': detail,
                'sites': sorted({site_of[q] for q in queues if q in site_of}),
                'queues': queues,
                'link': f'{PUBLIC}/panda/tasks/{tid}/'})
        return {'link': f'{PUBLIC}/panda/tasks/?processingtype=epicproduction',
                'items': items}

    def paused_tasks(self, site_name):
        """The paused pillar (COMP_SNAPSHOT.md, Paused): every production
        task paused in PanDA, wherever it is placed, oldest pause first.
        The pause time is the task's last state change."""
        sql = f'''SELECT t.jeditaskid, t.taskname, t.site,
                         COALESCE(t.statechangetime, t.modificationtime),
                         SUM(d.nfiles), SUM(d.nfilesfinished), SUM(d.nfilesfailed)
                  FROM "{self.S}"."jedi_tasks" t
                  LEFT JOIN "{self.S}"."jedi_datasets" d ON d.jeditaskid = t.jeditaskid
                       AND d.masterid IS NULL AND d.type IN ('input', 'pseudo_input')
                  WHERE t.status = 'paused' AND t.processingtype = 'epicproduction'
                  GROUP BY 1, 2, 3, 4 ORDER BY 4, 1'''
        from swf_epicprod.quiet_end import quiet_task_ids
        quiet = quiet_task_ids()        # ended quietly: never on the floor (EPICPROD_OPS.md)
        items, oldest = [], None
        for tid, name, queue, since, n, done, lost in _rows(sql, ()):
            if int(tid) in quiet:
                continue
            if since is not None and since.tzinfo is None:
                since = since.replace(tzinfo=dt_timezone.utc)  # PanDA stores UTC
            oldest = oldest or since
            local = since.astimezone(ZoneInfo('America/New_York')) if since else None
            n, done, lost = int(n or 0), int(done or 0), int(lost or 0)
            where = site_name.get(queue, queue) or 'no queue'
            items.append({
                'id': int(tid), 'name': name, 'queue': queue or '',
                'since': since.isoformat() if since else None,
                'link': f'{PUBLIC}/panda/tasks/{int(tid)}/',
                'detail': (f"{int(tid)} paused on {where}"
                           + (f" ({queue})" if queue and queue != where else '')
                           + (f" since {local:%m-%d %H:%M} ET" if local else '')
                           + f"; {done:,} of {n:,} files done, {lost:,} lost. {name}")})
        # Who paused each and why, where our tools paused it.
        accounts = _pause_accounts([i['id'] for i in items])
        for i in items:
            i['paused_by'], i['pause_reason'] = accounts.get(i['id'], (None, None))
        # The task list's window reaches back to the oldest pause.
        days = max(7, (self.now - oldest).days + 1) if oldest else 7
        listed = ', '.join(f"{i['id']} on {site_name.get(i['queue'], i['queue'])}"
                           + (f" since {datetime.fromisoformat(i['since']).astimezone(ZoneInfo('America/New_York')):%m-%d %H:%M} ET"
                              if i['since'] else '')
                           for i in items)
        return {'tasks': len(items),
                'link': f'{PUBLIC}/panda/tasks/?status=paused&processingtype=epicproduction&days={days}',
                'detail': (f"{len(items)} task{'s' if len(items) != 1 else ''} paused: {listed}"
                           if items else 'no production task is paused'),
                'items': items}

    def pc_arrivals(self, site_name, hours=24):
        """Science arriving at JLab over the last ``hours`` (24, as the
        completed tasks; Torre Wenaus, 2026-10-24), per physics
        configuration (COMP_SNAPSHOT.md, Arrivals): the RECO files the
        finished production jobs registered and their events, from each
        job's payload report, and the Event Service closes registered
        (``es_closes``), grouped by task and the task's PC and campaign.
        Newest arrival first. Each carries its physics in words, the plan's
        target, and the events delivered: those of the stored completion
        record, read without building it, and those registered since the
        daily snap it rests on."""
        plan, as_of = _plan_progress()
        window = self.now - timedelta(hours=hours)
        as_of = as_of or window
        since, recorded = (t.astimezone(dt_timezone.utc).replace(tzinfo=None) for t in (window, as_of))
        # materialized: each job's report is parsed once for both sums
        sql = f'''WITH done AS MATERIALIZED (
                    SELECT j.jeditaskid, t.taskname, t.status, j.computingsite, j.endtime,
                           COALESCE((m.metadata::jsonb -> 'payload' -> 'outputs' -> 'reco' ->> 'events')::bigint, 0) AS events
                  FROM "{self.S}"."jobsarchived4" j
                  JOIN "{self.S}"."jedi_tasks" t ON t.jeditaskid = j.jeditaskid
                  LEFT JOIN "{self.S}"."metatable" m ON m.pandaid = j.pandaid
                  WHERE j.endtime >= %s AND j.processingtype = 'epicproduction'
                    AND j.jobstatus = 'finished' AND j.jobmetrics ~ %s{self.not_trial('j.jeditaskid')})
                  SELECT jeditaskid, taskname, status, computingsite,
                         COUNT(*) FILTER (WHERE endtime >= %s), SUM(events) FILTER (WHERE endtime >= %s),
                         MIN(endtime) FILTER (WHERE endtime >= %s), MAX(endtime),
                         SUM(events) FILTER (WHERE endtime > %s)
                  FROM done GROUP BY 1, 2, 3, 4'''
        rows = _rows(sql, (min(since, recorded), metric_keys.regex('registration', 'registered'),
                           since, since, since, recorded))
        # Event Service closes, each a RECO file registered as it stood.
        es = {}
        for ended_at, events, queue, tid in self.es_closes():
            if tid is None or ended_at < min(window, as_of):
                continue
            e = es.setdefault((tid, queue), [0, 0, None, None, 0])
            if ended_at > as_of:
                e[4] += events
            if ended_at >= window:
                e[0] += 1
                e[1] += events
                e[2], e[3] = min(e[2] or ended_at, ended_at), max(e[3] or ended_at, ended_at)
        if es:
            tids = sorted({tid for tid, _q in es})
            tasks = {int(t): (name, status) for t, name, status in _rows(
                f'SELECT jeditaskid, taskname, status FROM "{self.S}"."jedi_tasks" WHERE jeditaskid = ANY(%s)',
                (tids,))}
            rows = list(rows) + [(tid, *tasks.get(tid, ('', '')), queue, *e)
                                 for (tid, queue), e in es.items()]
        pcs = _task_pcs({(int(r[0]), r[1]) for r in rows})
        by_pc = {}
        for tid, name, status, queue, files, events, first, last, since_record in rows:
            pc, physics, campaign = pcs.get(int(tid), (None, '', ''))
            key = (campaign, pc or f'task {int(tid)}')
            b = by_pc.setdefault(key, {'pc': pc, 'physics': physics, 'campaign': campaign,
                                       'files': 0, 'events': 0, 'since_record': 0,
                                       'tasks': set(), 'sites': set(), 'first': None, 'last': None,
                                       'running': False})
            # A configuration is finished when every task delivering to it
            # in the window has ended (Torre Wenaus, 2026-10-24: green on
            # the dashboard is for finished).
            b['running'] = b['running'] or status not in TASK_ENDED
            b['files'] += int(files or 0)
            b['events'] += int(events or 0)
            b['since_record'] += int(since_record or 0)
            b['tasks'].add(int(tid))
            b['sites'].add(site_name.get(queue, queue) or queue or '')
            first, last = _aware(first), _aware(last)
            b['first'] = min(x for x in (b['first'], first) if x) if (b['first'] or first) else None
            b['last'] = max(x for x in (b['last'], last) if x) if (b['last'] or last) else None
        et = ZoneInfo('America/New_York')
        items = []
        for key, b in by_pc.items():
            if not b['files']:
                continue        # registered after the record but before the window
            planned = plan.get((b['campaign'], b['pc'])) or {}
            delivered, target = planned.get('delivered_events'), planned.get('target')
            if delivered is not None:
                delivered += b['since_record']
            # Finished for this view (Torre Wenaus, 2026-10-24): every task
            # delivering in the window has ended, or the target is met; past
            # the target is met, not a fault, and the detail says by how much.
            met = bool(target) and delivered is not None and delivered >= target
            finished = met or not b['running']
            sites = ', '.join(sorted(s for s in b['sites'] if s))
            items.append({
                'pc': b['pc'] or '', 'campaign': b['campaign'], 'physics': b['physics'],
                'label': _physics_label(b['physics']), 'state': 'finished' if finished else 'running',
                'files': b['files'],
                'events': b['events'], 'tasks': sorted(b['tasks']), 'sites': sorted(s for s in b['sites'] if s),
                'first_at': b['first'].isoformat() if b['first'] else None,
                'last_at': b['last'].isoformat() if b['last'] else None,
                'delivered_events': delivered, 'target_events': target,
                'link': (f"{PUBLIC}/pcs/config/{b['pc']}/" if b['pc']
                         else f"{PUBLIC}/panda/tasks/{min(b['tasks'])}/"),
                'detail': (f"{b['pc'] or key[1]}: {b['physics'] or 'physics not recorded in PCS'}. "
                           f"{b['files']:,} RECO file{'s' if b['files'] != 1 else ''}, "
                           f"{b['events']:,} events in {hours} h"
                           + (f", at {b['last'].astimezone(et):%H:%M} ET"
                              if b['first'] and b['first'] == b['last'] else
                              f", {b['first'].astimezone(et):%H:%M} to {b['last'].astimezone(et):%H:%M} ET"
                              if b['first'] and b['last'] else '')
                           + f", from task{'s' if len(b['tasks']) != 1 else ''} "
                           + ', '.join(str(t) for t in sorted(b['tasks']))
                           + (f" at {sites}" if sites else '') + '.'
                           + (f" {b['campaign']} has {delivered:,} of {target:,} events ({100 * delivered / target:.0f}%)."
                              if delivered is not None and target else '')
                           + (' Target met.' if met else ' Finished.' if finished else ' Still running.'))})
        items.sort(key=lambda i: i['last_at'] or '', reverse=True)
        files = sum(i['files'] for i in items)
        events = sum(i['events'] for i in items)
        return {'pcs': len({i['pc'] or i['link'] for i in items}), 'files': files, 'events': events,
                'window_hours': hours, 'link': f'{PUBLIC}/snapper/epicprod/campaign/',
                'detail': (f"{len(items)} physics configuration{'s' if len(items) != 1 else ''} "
                           f"received {files:,} RECO files, {events:,} events at JLab in {hours} h"
                           if items else f'no science arrived at JLab in {hours} h'),
                'items': items}

    def live_summary(self, site_name):
        """The epicprod-live panel's standing line (COMP_SNAPSHOT.md, Live;
        Torre Wenaus, 2026-12-22: "new tasks. x/y finished/failed jobs"):
        the live window's production tasks created and jobs ended, with the
        breakdown by site as ``detail``. Errors are in the panel's level
        counts, plan approvals on physics-live."""
        since = self.now - timedelta(hours=LIVE_WINDOW_H)

        def by_site(pairs):
            out = {}
            for queue, n in pairs:
                name = site_name.get(queue) or short_name(queue) or 'no site'
                out[name] = out.get(name, 0) + int(n or 0)
            return sorted(((s, n) for s, n in out.items() if n), key=lambda x: (-x[1], x[0]))

        tasks = by_site(_rows(f'''
            SELECT site, COUNT(*) FROM "{self.S}"."jedi_tasks"
            WHERE creationdate >= %s AND processingtype = 'epicproduction'{self.not_trial()}
            GROUP BY 1''', (since.astimezone(dt_timezone.utc).replace(tzinfo=None),)))
        ended = self.ended('computingsite', since)
        finished = by_site((q, e['finished']) for q, e in ended.items())
        failed = by_site((q, e['failed']) for q, e in ended.items())

        def listed(label, pairs):
            pairs = [(k, n) for k, n in pairs if n]
            return [f"{label}: {', '.join(f'{k} {n:,}' for k, n in pairs)}"] if pairs else []

        return {'tasks': sum(n for _, n in tasks),
                'finished': sum(n for _, n in finished), 'failed': sum(n for _, n in failed),
                'detail': '\n'.join(listed('New tasks', tasks) + listed('Finished', finished)
                                    + listed('Failed', failed))}

    def completed_tasks(self, site_name, hours=24):
        """The production tasks that completed in the last ``hours``
        (COMP_SNAPSHOT.md, Completed): done (every input file finished) or
        finished (some lost), newest first, the completion time the
        task's end time."""
        since = self.now - timedelta(hours=hours)
        sql = f'''SELECT t.jeditaskid, t.taskname, t.site, t.status,
                         COALESCE(t.endtime, t.statechangetime),
                         SUM(d.nfiles), SUM(d.nfilesfinished), SUM(d.nfilesfailed)
                  FROM "{self.S}"."jedi_tasks" t
                  LEFT JOIN "{self.S}"."jedi_datasets" d ON d.jeditaskid = t.jeditaskid
                       AND d.masterid IS NULL AND d.type IN ('input', 'pseudo_input')
                  WHERE t.status IN ('done', 'finished') AND t.processingtype = 'epicproduction'
                    AND COALESCE(t.endtime, t.statechangetime) >= %s{self.not_trial('t.jeditaskid')}
                  GROUP BY 1, 2, 3, 4, 5 ORDER BY 5 DESC, 1 DESC'''
        items = []
        rows = _rows(sql, (since.astimezone(dt_timezone.utc).replace(tzinfo=None),))
        physics = _task_physics({(int(r[0]), r[1]) for r in rows})
        from swf_epicprod.quiet_end import quiet_task_ids
        quiet = quiet_task_ids()        # ended quietly: never on the floor (EPICPROD_OPS.md)
        rows = [r for r in rows if int(r[0]) not in quiet]
        for tid, name, queue, state, at, n, done, lost in rows:
            if at is not None and at.tzinfo is None:
                at = at.replace(tzinfo=dt_timezone.utc)  # PanDA stores UTC
            local = at.astimezone(ZoneInfo('America/New_York')) if at else None
            n, done, lost = int(n or 0), int(done or 0), int(lost or 0)
            where = site_name.get(queue, queue) or 'no queue'
            what = physics.get(int(tid), '')
            items.append({
                'id': int(tid), 'name': name, 'queue': queue or '', 'status': state,
                'at': at.isoformat() if at else None, 'physics': what,
                'link': f'{PUBLIC}/panda/tasks/{int(tid)}/',
                'detail': (f"{int(tid)} {state} on {where}"
                           + (f" ({queue})" if queue and queue != where else '')
                           + (f" at {local:%m-%d %H:%M} ET" if local else '')
                           + f"; {done:,} of {n:,} files done, {lost:,} lost."
                           + (f" {what}." if what else '') + f" {name}")})
        return {'tasks': len(items), 'window_hours': hours,
                'link': f'{PUBLIC}/panda/tasks/?processingtype=epicproduction&days=1',
                'detail': (f"{len(items)} task{'s' if len(items) != 1 else ''} completed in {hours} h"
                           if items else f'no production task completed in {hours} h'),
                'items': items}

    def opened(self):
        """Harvester workers per queue in the last hour: started (a slot
        opened: the pilot got a slot at the site) and submitted (sent to
        the site's batch system or pool, not yet a slot)."""
        sql = f'''SELECT computingsite,
                         SUM(CASE WHEN starttime >= %s THEN 1 ELSE 0 END),
                         SUM(CASE WHEN submittime >= %s THEN 1 ELSE 0 END)
                  FROM "{self.S}"."harvester_workers"
                  WHERE starttime >= %s OR submittime >= %s GROUP BY 1'''
        h = self.hour_ago
        return {site: (int(s or 0), int(n or 0)) for site, s, n in _rows(sql, (h, h, h, h))}

    def workers_now(self):
        """Harvester workers per queue now, from PanDA's own table: (running,
        submitted). The pilot-supply reading of a queue whose harvester
        sends us no report (NERSC's, run by PanDA operations)."""
        sql = f'''SELECT computingsite,
                         SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END),
                         SUM(CASE WHEN status = 'submitted' THEN 1 ELSE 0 END)
                  FROM "{self.S}"."harvester_workers"
                  WHERE status IN ('running', 'submitted') AND submittime >= %s GROUP BY 1'''
        return {site: (int(r or 0), int(s or 0))
                for site, r, s in _rows(sql, (self.now - timedelta(days=7),))}

    def queue_status(self, names):
        sql = f'''SELECT panda_queue, data->>'status' FROM "{self.S}"."schedconfig_json"
                  WHERE panda_queue = ANY(%s)'''
        return {q: (st or '') for q, st in _rows(sql, (list(names),))}

    def jlab_worker_outcomes(self):
        """Commissioning evidence, including failures before a pilot gets a job.

        Harvester can stamp starttime when it discovers a finished worker, so
        this deliberately reports statuses, not inferred starts or runtimes.
        """
        rows = _rows(f'''SELECT status, COUNT(*)
                        FROM "{self.S}"."harvester_workers"
                        WHERE computingsite = %s AND submittime >= %s
                        GROUP BY status''',
                     ('JLAB_PanDA_1', self.now - timedelta(hours=48)))
        counts = {status: int(n) for status, n in rows}
        latest = _rows(f'''SELECT workerid, status, diagmessage, submittime
                          FROM "{self.S}"."harvester_workers"
                          WHERE computingsite = %s ORDER BY submittime DESC LIMIT 1''',
                       ('JLAB_PanDA_1',))
        last = latest[0] if latest else None
        detail = ', '.join(f'{n} {status}' for status, n in sorted(counts.items()))
        reason = f'commissioning; workers submitted in 48 h: {detail or "none"}'
        if last:
            reason += f'; latest worker {last[0]}: {last[1]}'
            if last[2]:
                reason += f' ({str(last[2])[:240]})'
        return {'counts_48h': counts, 'latest_worker': last[0] if last else None,
                'latest_submitted_at': last[3].isoformat() if last and last[3] else None,
                'reason': reason,
                'level': 'red' if counts.get('failed') or counts.get('cancelled') else 'grey'}

    def front_decisions(self, names):
        from monitor_app.models import AppLog
        out = {}
        since = self.now - timedelta(hours=3)
        for q in names:
            rec = (AppLog.objects.filter(app_name='epicprod', timestamp__gte=since,
                                         extra_data__action='front_decision',
                                         extra_data__subject_key=q)
                   .order_by('-timestamp').values_list('extra_data', flat=True).first())
            if rec:
                out[q] = rec
        return out

    def osg_pool(self):
        from monitor_app.host_reports import latest
        found = latest(OSG_SUBMIT_HOST)
        if not found:
            return None
        record = found.get('record') or {}
        pool = record.get('pool') or {}
        return {'admitted': pool.get('slots_admitted'), 'total': pool.get('slots_total'),
                'age_seconds': found.get('age_seconds'),
                'fair_share': _fair_share(record.get('negotiators'), found.get('age_seconds'))}

    def pilots(self):
        """Per queue, the pilot slots waiting at the site and running by
        harvester's own count, its waiting limit, and for the OSG queues
        the idle pilots the submit schedd holds and the last hour's counts
        of those that can start, from the host reporters' records (no
        remote call)."""
        from monitor_app.host_reports import latest
        out = {}
        for key in HARVESTER_REPORTS:
            found = latest(key)
            if not found:
                continue
            record = found.get('record') or {}
            db = record.get('harvester_db') or {}
            now = db.get('workers_now') or {}
            try:
                demand_at = datetime.fromisoformat(db['cache_updates']['job_statistics.json']).replace(tzinfo=dt_timezone.utc)
                demand_age = (self.now - demand_at).total_seconds()
            except (KeyError, ValueError, TypeError):
                demand_age = None
            # the limit harvester applied, from its adjuster log; pq_table's
            # n_queue_limit_worker is only the cap it is computed under
            applied = (record.get('adjustment') or {}).get('queues') or {}
            limits = {r['queue']: r for r in (record.get('harvester_db') or {}).get('launch_limits', [])
                      if isinstance(r, dict) and 'queue' in r}
            for q in (set(now) - {'error'}) | set(applied) | set(limits):
                w = now.get(q) or {}
                a = applied.get(q) or {}
                limit = effective_waiting_limit(limits.get(q), a, self.now)
                fixed = q in limits and _fixed_limit(limits[q])
                adjustment_error = ((record.get('adjustment') or {}).get('read') or {}).get('error')
                out[q] = {
                    'error': db.get('error') or now.get('error') or (
                        f'cannot read adjuster log: {adjustment_error}' if adjustment_error and not fixed else None),
                    'demand_age_seconds': demand_age,
                    'demand_max_age_seconds': DEMAND_MAX_AGE_SECONDS.get(key, 900),
                    'report_stale_seconds': 180 if key == 'osgsub01-harvester' else REPORT_STALE_SECONDS,
                    # harvester's idle is a pilot evicted back to waiting
                    'waiting': int(w.get('submitted') or 0) + int(w.get('idle') or 0),
                    'waiting_schedd': None,
                    'startable_recent': None,
                    'limit': limit,
                    'limit_source': 'database' if fixed else 'adjuster',
                    'limit_at': a.get('at'),
                    'max_workers': (limits.get(q) or {}).get('max_workers'),
                    'running': int(w.get('running') or 0),
                    'per_slot': PILOTS_PER_WORKER.get(q, 1),
                    'report': key,
                    'report_age_seconds': found.get('age_seconds'),
                }
        found = latest(OSG_SUBMIT_HOST)
        record = (found or {}).get('record') or {}
        recent = record.get('startable_recent')
        if isinstance(recent, dict) and 'error' not in recent:
            for q in set(recent) & set(out):
                out[q]['startable_recent'] = recent[q]
        idle = record.get('idle_analysis')
        if isinstance(idle, dict) and 'error' not in idle:
            # the reporter lists every queue that has an idle pilot
            for q, p in out.items():
                if p['report'] == f'{OSG_SUBMIT_HOST}-harvester':
                    p['waiting_schedd'] = int((idle.get(q) or {}).get('idle') or 0)
                    p['schedd_age_seconds'] = found.get('age_seconds')
        return {q: _pilot_display(p) for q, p in out.items()}

    def execute_sites(self, queues):
        sql = f'''SELECT COALESCE(NULLIF(destinationsite, ''), ''), COUNT(*),
                         SUM(GREATEST(COALESCE(corecount, 1), 1))
                  FROM "{self.S}"."jobsactive4"
                  WHERE jobstatus = 'running' AND computingsite = ANY(%s) GROUP BY 1'''
        running = {d: (int(n), int(c or 0)) for d, n, c in _rows(sql, (list(queues),))}
        sql = f'''
            SELECT COALESCE(NULLIF(destinationsite, ''), ''), jobstatus, COUNT(*),
                   SUM(GREATEST(COALESCE(corecount, 1), 1)
                       * EXTRACT(EPOCH FROM (endtime - starttime))) / 3600.0
            FROM (
              SELECT destinationsite, jobstatus, corecount, endtime, starttime FROM "{self.S}"."jobsactive4"
               WHERE endtime >= %s AND computingsite = ANY(%s) AND jobstatus IN ('finished', 'failed')
              UNION ALL
              SELECT destinationsite, jobstatus, corecount, endtime, starttime FROM "{self.S}"."jobsarchived4"
               WHERE endtime >= %s AND computingsite = ANY(%s) AND jobstatus IN ('finished', 'failed')) t
            GROUP BY 1, 2'''
        ended = {}
        for d, status, n, core_h in _rows(sql, (self.hour_ago, list(queues), self.hour_ago, list(queues))):
            e = ended.setdefault(d, {'finished': 0, 'failed': 0,
                                     'finished_core_h': 0.0, 'failed_core_h': 0.0})
            e[status] = int(n)
            e[f'{status}_core_h'] = round(float(core_h or 0), 1)
        out = []
        for name in sorted(set(running) | set(ended),
                           key=lambda s: -(running.get(s, (0, 0))[0])):
            r_jobs, r_cores = running.get(name, (0, 0))
            e = ended.get(name, {'finished': 0, 'failed': 0,
                                 'finished_core_h': 0.0, 'failed_core_h': 0.0})
            label = _uncut_site(name) or 'not reported'
            out.append({
                'id': re.sub(r'[^a-z0-9]+', '-', label.lower()).strip('-'),
                'name': label,
                'short': short_name(label),
                'running': r_jobs,
                'finished_1h': e['finished'], 'failed_1h': e['failed'],
                'capacity': None, 'capacity_source': None,
                'in_use': r_cores,
                'finished_core_h_1h': e['finished_core_h'],
                'failed_core_h_1h': e['failed_core_h'],
                'health': _health({'prod_activity': _activity_part(e['finished'], e['failed'])}),
                # the execute site's jobs, by the site its pilot reported
                'links': ({'jobs': f'{PUBLIC}/panda/jobs/?execsite={quote(name)}&days=1'}
                          if name else {}),
            })
        return out

    def science_arrivals(self, since=None, until=None, bin_seconds=None):
        """Per queue and output kind, the science files the last hour's
        finished production jobs registered in JLab Rucio, with their bytes
        and events: each DID the payload report's registration lists,
        joined by file name to the output it reports. A clash registered
        under a derived name (outcome ``diverted``) is a registered file
        whose name matches no output, so it counts with kind ``other`` and
        no bytes. PanDA's own file table holds no science output, since
        production tasks register their outputs themselves. ``since`` and
        ``until`` set another window; ``bin_seconds`` keys the result by
        the end of the job's end-time bin (epoch seconds) in place of the
        queue."""
        key = (f'((FLOOR(EXTRACT(EPOCH FROM d.endtime) / {int(bin_seconds)}) + 1)'
               f' * {int(bin_seconds)})::bigint' if bin_seconds else 'd.site')
        sql = f'''
            WITH r AS (
              SELECT j.computingsite AS site, j.endtime, m.metadata::jsonb -> 'payload' AS p
              FROM "{self.S}"."metatable" m JOIN "{self.S}"."jobsarchived4" j ON j.pandaid = m.pandaid
              WHERE j.endtime >= %s AND j.endtime < %s
                AND j.processingtype = 'epicproduction' AND j.jobstatus = 'finished'
                AND (j.jobmetrics ~ %s OR j.jobmetrics ~ %s){self.not_trial('j.jeditaskid')}),
            d AS (
              SELECT r.site, r.endtime, r.p, did FROM r, jsonb_array_elements_text(
                CASE WHEN jsonb_typeof(r.p -> 'registration' -> 'dids') = 'array'
                     THEN r.p -> 'registration' -> 'dids' ELSE '[]'::jsonb END) did)
            SELECT {key}, COALESCE(o.key, 'other'), COUNT(*),
                   SUM((o.value ->> 'bytes')::bigint), SUM((o.value ->> 'events')::bigint)
            FROM d LEFT JOIN LATERAL (
              SELECT o.key, o.value FROM jsonb_each(
                CASE WHEN jsonb_typeof(d.p -> 'outputs') = 'object'
                     THEN d.p -> 'outputs' ELSE '{{}}'::jsonb END) o
              WHERE d.did LIKE '%%/' || (o.value ->> 'file') LIMIT 1) o ON true
            GROUP BY 1, 2'''
        out = {}
        for k, kind, n, nbytes, events in _rows(sql, (since or self.hour_ago, until or self.now,
                                                      metric_keys.regex('registration', 'registered'),
                                                      metric_keys.regex('registration', 'diverted'))):
            out.setdefault(int(k) if bin_seconds else (k or ''), {})[kind] = (
                int(n), int(nbytes or 0), int(events or 0))
        # Event Service closes, each a RECO file registered as it stood,
        # keyed by the close's end; a close record carries no byte count.
        start, end = since or self.hour_ago, until or self.now
        for ended_at, events, queue, _tid in self.es_closes():
            if not start <= ended_at < end:
                continue
            k = (int((ended_at.timestamp() // bin_seconds + 1) * bin_seconds)
                 if bin_seconds else queue)
            n, nbytes, ev = out.setdefault(k, {}).get('reco', (0, 0, 0))
            out[k]['reco'] = (n + 1, nbytes, ev + events)
        return out

    def registration_outcomes(self, since=None, until=None, bin_seconds=None):
        """Per queue, the last hour's finished production jobs by the
        payload's registration outcome (``payloadRegistration``), and the
        end time of the newest that registered. ``since``, ``until`` and
        ``bin_seconds`` as for ``science_arrivals``."""
        key = (f'((FLOOR(EXTRACT(EPOCH FROM endtime) / {int(bin_seconds)}) + 1)'
               f' * {int(bin_seconds)})::bigint' if bin_seconds else 'computingsite')
        sql = f'''
            SELECT {key}, {metric_keys.sql_value('registration', value='[A-Za-z_]+')},
                   COUNT(*), MAX(endtime)
            FROM "{self.S}"."jobsarchived4"
            WHERE endtime >= %s AND endtime < %s
              AND processingtype = 'epicproduction' AND jobstatus = 'finished'{self.not_trial()}
            GROUP BY 1, 2'''
        out, last = {}, None
        for k, outcome, n, end in _rows(sql, (since or self.hour_ago, until or self.now)):
            out.setdefault(int(k) if bin_seconds else (k or ''), {})[outcome or ''] = int(n)
            if outcome == 'registered' and end is not None and (last is None or end > last):
                last = end
        return out, _aware(last)

    def log_arrivals(self):
        """Per queue, the log tarballs of the last hour's ended production
        jobs that reached BNL Rucio, with their bytes, and the jobs that
        failed at log stage-out. A failed job's log is registered too
        (PanDA marks every file of a failed job failed, but its log is at
        BNL_PROD_DISK_1, checked 2026-10-22), so only a job failed at log
        stage-out, or one whose pilot held its log in the stage-out bucket
        (``logHeld``), has no log there."""
        stageout = (f"(j.piloterrorcode IN ({','.join(str(c) for c in LOG_STAGEOUT_CODES)}) "
                    f"OR j.piloterrordiag ILIKE %s)")
        missing = f"((j.jobstatus = 'failed' AND {stageout}) OR COALESCE(j.jobmetrics, '') LIKE %s)"
        sql = f'''
            SELECT j.computingsite,
                   SUM(CASE WHEN {missing} THEN 0 ELSE 1 END),
                   SUM(CASE WHEN {missing} THEN 0 ELSE f.fsize END),
                   SUM(CASE WHEN j.jobstatus = 'failed' AND {stageout} THEN 1 ELSE 0 END),
                   MAX(CASE WHEN {missing} THEN NULL ELSE j.endtime END)
            FROM (
              SELECT pandaid, computingsite, jobstatus, jobmetrics, piloterrorcode, piloterrordiag, endtime
                FROM "{self.S}"."jobsarchived4"
               WHERE endtime >= %s AND processingtype = 'epicproduction' AND jobstatus IN ('finished', 'failed'){self.not_trial()}
              UNION ALL
              SELECT pandaid, computingsite, jobstatus, jobmetrics, piloterrorcode, piloterrordiag, endtime
                FROM "{self.S}"."jobsactive4"
               WHERE endtime >= %s AND processingtype = 'epicproduction' AND jobstatus IN ('finished', 'failed'){self.not_trial()}) j
            JOIN "{self.S}"."filestable4" f ON f.pandaid = j.pandaid AND f.type = 'log'
            GROUP BY 1'''
        diag, held = '%stage-out%', '%logHeld=%'
        rows = _rows(sql, (diag, held, diag, held, diag, diag, held, self.hour_ago, self.hour_ago))
        out, last = {}, None
        for site, n, nbytes, failed, end in rows:
            out[site or ''] = (int(n or 0), int(nbytes or 0), int(failed or 0))
            if end is not None and (last is None or end > last):
                last = end
        return out, _aware(last)

    def latest_finished(self, metrics_regex, negate=False):
        """The end time of the newest finished production job in two days
        whose job metrics match (or, negated, do not match) the regular
        expression: the newest arrival when none arrived in the last hour."""
        last = _rows(f'''
            SELECT MAX(endtime) FROM "{self.S}"."jobsarchived4"
            WHERE endtime >= %s AND processingtype = 'epicproduction' AND jobstatus = 'finished'
              AND COALESCE(jobmetrics, '') {'!' if negate else ''}~ %s{self.not_trial()}''',
                     (self.now - timedelta(days=2), metrics_regex))[0][0]
        return _aware(last)

    def jlab_flow(self, edges):
        """The JLab output flow on the trends axis (COMP_SNAPSHOT.md,
        Storage): per bin, the science files finished production jobs
        registered and their bytes, and the jobs whose registration did not
        complete, grouped by the job's end, through the hour's own
        reducers. A bin's jobs are final once archived, so the bins are
        kept (cached product ``jlab_flow:v1``) and each build reads again
        the JLAB_FLOW_REREAD_BINS bins before the newest kept one, and
        backfills JLAB_FLOW_BACKFILL_BINS of the window's bins not yet
        kept: a read of the whole window at once takes minutes. A bin not
        yet read is null."""
        from .models import CachedProduct

        width = int((edges[1] - edges[0]).total_seconds())
        ends = [int(e.timestamp()) for e in edges[1:]]
        row = CachedProduct.objects.filter(key=JLAB_FLOW_KEY).first()
        kept = {int(k): v for k, v in ((row.value or {}).get('bins') or {}).items()} if row else {}
        first = int(edges[0].timestamp())
        # Spans (start, end] of bin ends to read: the newest bins again, and
        # one hour of the window's bins not yet kept, before the oldest kept.
        if kept:
            spans = [(max(first, max(kept) - JLAB_FLOW_REREAD_BINS * width), ends[-1])]
            oldest = min(t for t in kept if t >= ends[0]) if any(t >= ends[0] for t in kept) else ends[-1]
            if oldest - width > first:
                spans.append((max(first, oldest - width - JLAB_FLOW_BACKFILL_BINS * width),
                              oldest - width))
        else:
            spans = [(max(first, ends[-1] - JLAB_FLOW_BACKFILL_BINS * width), ends[-1])]
        for start, end in spans:
            since = datetime.fromtimestamp(start, dt_timezone.utc)
            until = datetime.fromtimestamp(end, dt_timezone.utc)
            arrivals = self.science_arrivals(since=since, until=until, bin_seconds=width)
            outcomes, _last = self.registration_outcomes(since=since, until=until,
                                                         bin_seconds=width)
            for t in ends:
                if start < t <= end:
                    kinds = arrivals.get(t, {}).values()
                    kept[t] = [sum(n for n, _b, _e in kinds), sum(b for _n, b, _e in kinds),
                               sum(outcomes.get(t, {}).get(k, 0) for k in REGISTRATION_OWED)]
        kept = {t: v for t, v in kept.items() if t >= ends[0]}
        from .cached_product import stores
        if stores():
            CachedProduct.objects.update_or_create(
                key=JLAB_FLOW_KEY, defaults={'value': {'bins': {str(t): v for t, v in kept.items()}},
                                             'built_at': timezone.now()})
        column = {t: v for t, v in kept.items()}
        return {
            'files': [column[t][0] if t in column else None for t in ends],
            'bytes': [column[t][1] if t in column else None for t in ends],
            'registration_incomplete_jobs': [column[t][2] if t in column else None for t in ends],
        }

    def storage(self, site_of, edges=None, running=None):
        """The E1s' Rucio storage (docs/COMP_SNAPSHOT.md, Storage): what
        arrived in the last hour, what did not, what is still owed, the
        output RSE's capacity, and the health. ``running`` is the
        production jobs running now (``production_running``); with none,
        the age of the newest JLab registration reads grey."""
        def site_id(queue):
            return site_of.get(queue) or re.sub(r'[^a-z0-9]+', '-', (queue or 'not reported').lower()).strip('-')

        # JLab Rucio: science data
        arrivals = self.part('science_arrivals', self.science_arrivals, None)
        outcomes, last = self.part('registration_outcomes', self.registration_outcomes, (None, None))
        reg = {}
        for per in (outcomes or {}).values():
            for k, n in per.items():
                reg[k] = reg.get(k, 0) + n
        if outcomes is None:
            reg_part = _part('grey', None, 'registration outcomes not read')
        else:
            registered = reg.get('registered', 0) + reg.get('diverted', 0)
            unsettled = sum(reg.get(k, 0) for k in REGISTRATION_OWED)
            done = registered + unsettled
            if done == 0:
                reg_part = _part('grey', 0, 'no finished jobs in the last hour')
            else:
                share = unsettled / done
                reg_part = _part('red' if share > 0.5 else 'amber' if share > 0.05 else 'green',
                                 round(share, 3),
                                 f'{registered} registered, {unsettled} not registered (pending or unfinished)')
        if last is None:
            last = self.part('latest_registration',
                             lambda: self.latest_finished(metric_keys.regex('registration', 'registered')), None)
        es_last = max((t for t, _e, _q, _tid in self.es_closes()), default=None)
        if es_last is not None and (last is None or es_last > last):
            last = es_last
        jlab_age = max(0, int((self.now - last).total_seconds())) if last is not None else None
        age_min = round(jlab_age / 60, 1) if jlab_age is not None else None
        if running == 0:
            # Nothing runs, so nothing is due to arrive: the age is no
            # evidence either way.
            arrival = _part('grey', age_min,
                            'no production job running'
                            + (f'; latest output registered {age_min} min ago' if age_min is not None
                               else '; no output registered in two days'))
        elif last is None:
            arrival = _part('red', None, 'no output registered in two days')
        else:
            arrival = _part('green' if age_min <= 30 else 'amber' if age_min <= 120 else 'red',
                            age_min, f'latest output registered {age_min} min ago')
        jlab_sites, by_kind = {}, {}
        for queue, kinds in (arrivals or {}).items():
            s = jlab_sites.setdefault(site_id(queue), {'arrived_1h': 0, 'bytes_1h': 0, 'failed_1h': 0})
            for kind, (n, nbytes, events) in kinds.items():
                s['arrived_1h'] += n
                s['bytes_1h'] += nbytes
                k = by_kind.setdefault(kind, {'files': 0, 'bytes': 0, 'events': 0})
                k['files'] += n
                k['bytes'] += nbytes
                k['events'] += events
        for queue, per in (outcomes or {}).items():
            owed = sum(per.get(k, 0) for k in REGISTRATION_OWED)
            if owed:
                jlab_sites.setdefault(site_id(queue), {'arrived_1h': 0, 'bytes_1h': 0,
                                                       'failed_1h': 0})['failed_1h'] += owed
        jlab_pending = self.part('jlab_pending', _jlab_pending, None)
        capacity = self.part('storage_record', _storage_capacity, None)
        flow = self.part('jlab_flow', lambda: self.jlab_flow(edges), None) if edges else None

        # BNL Rucio: logs
        logs, last_log = self.part('log_arrivals', self.log_arrivals, (None, None))
        if logs is None:
            log_part = _part('grey', None, 'log stage-out not read')
            log_failed = None
        else:
            log_failed = sum(f for _n, _b, f in logs.values())
            log_part = _part('red' if log_failed >= 50 else 'amber' if log_failed >= 5 else 'green',
                             log_failed, f'{log_failed} jobs failed at log stage-out in the last hour')
        bnl_sites = {}
        for queue, (n, nbytes, failed) in (logs or {}).items():
            s = bnl_sites.setdefault(site_id(queue), {'arrived_1h': 0, 'bytes_1h': 0, 'failed_1h': 0})
            s['arrived_1h'] += n
            s['bytes_1h'] += nbytes
            s['failed_1h'] += failed
        if last_log is None:
            last_log = self.part('latest_log',
                                 lambda: self.latest_finished('(^|[[:space:]])logHeld=', negate=True), None)
        log_pending = self.part('log_pending', _log_pending, None)

        def site_rows(sites):
            return [dict(site=k, **v) for k, v in
                    sorted(sites.items(), key=lambda kv: -kv[1]['arrived_1h'])]

        return [
            {'id': 'jlab-rucio', 'name': 'JLab Rucio', 'holds': 'science data',
             'status': 'live', 'counts': 'files',
             'arrived_1h': (sum(k['files'] for k in by_kind.values()) if arrivals is not None else None),
             'bytes_1h': (sum(k['bytes'] for k in by_kind.values()) if arrivals is not None else None),
             'events_1h': (sum(k['events'] for k in by_kind.values()) if arrivals is not None else None),
             'arrived_by_kind_1h': ({k: v['files'] for k, v in by_kind.items()}
                                    if arrivals is not None else None),
             'failed_1h': (sum(reg.get(k, 0) for k in REGISTRATION_OWED) if outcomes is not None else None),
             'pending': (jlab_pending or {}).get('pending'),
             'pending_parts': (jlab_pending or {}).get('parts'),
             'pending_at': (jlab_pending or {}).get('at'),
             'latest_arrival_s': jlab_age,
             'flow': flow,
             'by_site': site_rows(jlab_sites),
             'capacity': (capacity or {}).get('output'),
             'capacity_total': (capacity or {}).get('science'),
             'rses': (capacity or {}).get('rses') or [],
             'health': _health({'registration': reg_part, 'latest_arrival': arrival}),
             'links': {'storage': f'{PUBLIC}/panda/storage-doors/',
                       'arrived': f'{PUBLIC}/snapper/epicprod/storage/',
                       'failed': incomplete_registration_link(self.now),
                       'pending': f'{PUBLIC}/pcs/stash/'}},
            {'id': 'bnl-rucio', 'name': 'BNL Rucio', 'holds': 'logs',
             'status': 'live', 'counts': 'logs',
             'arrived_1h': (sum(n for n, _b, _f in logs.values()) if logs is not None else None),
             'bytes_1h': (sum(b for _n, b, _f in logs.values()) if logs is not None else None),
             'events_1h': None,
             'arrived_by_kind_1h': None,
             'failed_1h': log_failed,
             'pending': (log_pending or {}).get('pending'),
             'pending_parts': (log_pending or {}).get('parts'),
             'pending_at': (log_pending or {}).get('at'),
             'latest_arrival_s': (max(0, int((self.now - last_log).total_seconds()))
                                  if last_log is not None else None),
             'by_site': site_rows(bnl_sites),
             'capacity': None,
             'rses': [],
             'health': _health({'log_stageout': log_part}),
             'links': {'storage': f'{PUBLIC}/panda/storage-doors/',
                       'arrived': f'{PUBLIC}/panda/jobs/?status=finished&days=1',
                       'failed': f'{PUBLIC}/panda/errors/?error_source=pilot&days=1',
                       'pending': None}},
        ]


def _primary_queue(queues):
    return max(queues, key=lambda q: (
        {'live': 3, 'commissioning': 2, 'off': 1}.get(q['status'], 0),
        q.get('running') or 0), default=None)


def _production_display(queue, status, cfg):
    return status == 'live' or (
        queue == 'BNL_ePIC_GOOGLE_es' and status == 'commissioning'
        and bool(cfg.get('gke_pilots.enabled'))
        and int(cfg.get('gke_pilots.max_pods') or 0) > 0)


def _sites_config():
    """The site groups of ``comp.sites``, each with its queues from the
    queue registry in the registry's order, shown with the registry's
    status; a registry site with no group is shown under its own id."""
    from monitor_app.models import SysConfig
    from swf_epicprod import queues as registry
    value = SysConfig.get_setting('comp.sites', DEFAULT_SITES)
    groups = [g for g in (value if isinstance(value, list) else DEFAULT_SITES)
              if isinstance(g, dict) and g.get('id')]
    by_site = registry.room_queues()
    out = []
    for g in [*groups, *({'id': s, 'name': s} for s in by_site if s not in {g['id'] for g in groups})]:
        site = {k: v for k, v in g.items() if k != 'queues'}
        site['name'] = short_name(site.get('name') or site['id'])
        site['queues'] = [{'id': e['queue'], 'status': registry.ROOM_STATUS.get(e['status']),
                           'status_reason': e['reason']} for e in by_site.get(g['id'], [])]
        out.append(site)
    return out


def build():
    """Build the record (docs/COMP_SNAPSHOT.md, schema 1)."""
    from monitor_app.models import SysConfig
    from monitor_app.panda.census import queue_census
    from swf_epicprod import queues as registry

    t0 = time.monotonic()
    b = _Build()
    sites_cfg = _sites_config()
    names = [q['id'] for s in sites_cfg for q in s.get('queues', [])]
    cfg = SysConfig.get_config()

    census = b.part('census', lambda: (queue_census() or {}).get('queues') or {}, {})
    ended = b.part('ended', lambda: b.ended('computingsite'), {})
    failures = b.part('failures', b.top_failures, {})
    opened = b.part('harvester', b.opened, {})
    node_ceilings = _node_ceilings()
    workers = b.part('harvester_workers', b.workers_now, {})
    pandastatus =b.part('queue_status', lambda: b.queue_status(names), {})
    decisions = b.part('front', lambda: b.front_decisions(names), {})
    pool = b.part('osg_pool', b.osg_pool, None)
    pilots = b.part('pilots', b.pilots, {})
    activated = b.part('activated', pilot_supply.activated_jobs, None)
    drift = b.part('queue_drift', _queue_drift, [])
    jlab_workers = (b.part('jlab_workers', b.jlab_worker_outcomes, None)
                    if 'JLAB_PanDA_1' in names else None)

    sites = []
    for s in sites_cfg:
        queues = []
        for qc in s.get('queues', []):
            q = qc['id']
            c = census.get(q) or {}
            by_status = c.get('by_status') or {}
            e = ended.get(q) or {'finished': 0, 'failed': 0, 'finished_core_h': 0.0, 'failed_core_h': 0.0}
            d = decisions.get(q) or {}
            dc = d.get('counts') or d
            running = int((by_status.get('running') or {}).get('jobs', 0))
            running_cores = int((by_status.get('running') or {}).get('cores', running))
            starting = int((by_status.get('starting') or {}).get('jobs', 0))
            in_panda = q in pandastatus
            status = qc.get('status') or ('live' if in_panda else 'not_built')
            reason = qc.get('status_reason') or ('' if in_panda else 'not in PanDA')
            if q == 'JLAB_PanDA_1' and status != 'live':
                reason = (jlab_workers or {}).get('reason',
                           'commissioning; worker status unavailable')

            # capacity, best source first
            capacity, source = None, None
            configured = cfg.get(f'comp.capacity.{q}')
            if configured:
                capacity, source = int(configured), 'configured'
            elif s.get('execute_sites') and pool and pool.get('admitted') is not None:
                # one pool behind every OSG queue: the site carries it once
                capacity, source = int(pool['admitted']), 'pool, shared'
            elif (c.get('calibration') or {}).get('peak_running'):
                capacity, source = int(c['calibration']['peak_running']), 'observed peak'

            if status != 'live':
                capacity, source = None, None
            if status == 'live':
                activity = _activity_part(e['finished'], e['failed'])
                canary = dc.get('canary') or 'unknown'
                canary_part = _part({'healthy': 'green', 'failing': 'red'}.get(canary, 'grey'), canary,
                                    f'canary {canary}')
                top = (failures.get(q) or [])
                ended_n = e['finished'] + e['failed']
                if not ended_n:
                    snap = _part('grey', 0, 'no jobs ended in the last hour')
                elif top and top[0][1] * 2 > ended_n and e['failed'] >= 10:
                    snap = _part('red', top[0][1], f'{top[0][1]} x {top[0][0]}')
                elif e['failed'] * 4 > ended_n:
                    snap = _part('amber', e['failed'], f'top: {top[0][1]} x {top[0][0]}' if top else '')
                else:
                    snap = _part('green', e['failed'],
                                 f'top: {top[0][1]} x {top[0][0]}' if top else 'no failures')
                if q in registry.AGENT_SUPPLIED:
                    supply = _gke_workers(cfg)[2]
                else:
                    supply = _pilot_supply_part(pilots.get(q), int(c.get('not_started') or 0),
                                                *opened.get(q, (0, 0)), workers=workers.get(q),
                                                operator_limit=(_worker_limit(cfg, q) or {}).get('limit'),
                                                node_ceiling=node_ceilings.get(q),
                                                startable=(pilot_supply.judge(pilots.get(q), activated.get(q, 0), b.now)
                                                           if activated is not None else None))
                health = _health({'prod_activity': activity, 'canary': canary_part,
                                  'snapper_errors': snap, 'pilot_supply': supply})
            else:
                health = _health({'status': _part('grey', status, reason or status)})
                if q == 'JLAB_PanDA_1':
                    health = _health({'status': _part(
                        (jlab_workers or {}).get('level', 'amber'), status, reason)})

            queues.append({
                'id': q, 'name': qc.get('name') or q,
                'status': status, 'status_reason': reason,
                # PanDA's worker table now (running, submitted): the nodes a
                # whole-node queue holds, held against its ceiling (Report).
                'workers_now': (dict(zip(('running', 'submitted'), workers[q]))
                                if workers.get(q) else None),
                'production_display': _production_display(q, status, cfg),
                'running': running, 'starting': starting,
                'queued': int(c.get('not_started') or 0),
                'ungenerated': int(c.get('ungenerated') or 0),
                'harvester_slots_opened_1h': opened.get(q, (0, 0))[0],
                'harvester_pilots_submitted_1h': opened.get(q, (0, 0))[1],
                # the hour of counts behind the judgment stays out of the record
                'pilots': ({k: v for k, v in pilots[q].items() if k != 'startable_recent'}
                           if pilots.get(q) else None),
                'finished_1h': e['finished'], 'failed_1h': e['failed'],
                'capacity': capacity, 'capacity_source': source,
                'in_use': running_cores,
                'finished_core_h_1h': e['finished_core_h'],
                'failed_core_h_1h': e['failed_core_h'],
                'front': {'state': d.get('outcome'), 'reason': d.get('reason'),
                          'feed': dc.get('feed_switch')},
                'health': health,
                'links': {
                    'panda_queue': f'{PUBLIC}/panda/epic-queues/{q}/',
                    'snapper': f'{PUBLIC}/panda/errors/?site={q}',
                    # the canary root redirects, which the proxy cannot relay
                    'canary': f'{PUBLIC}/canary/probes/',
                    # the pillars' drilldowns: the queue's running jobs, its
                    # queued jobs (the census's not-started set, `queued`
                    # here), and its harvester workers
                    'running': f'{PUBLIC}/panda/jobs/?site={q}&status=running&days=2',
                    'queued': f'{PUBLIC}/panda/jobs/?site={q}&status=queued&days=30',
                    'slots': f'{PUBLIC}/panda/epic-queues/{q}/#workers',
                },
            })
        if s.get('execute_sites') and pool and pool.get('admitted') is not None:
            site_capacity, site_source = int(pool['admitted']), 'pool'
        else:
            caps = [q['capacity'] for q in queues if q['capacity'] is not None]
            site_capacity = sum(caps) if caps else None
            site_source = ('+'.join(sorted({q['capacity_source'] for q in queues if q['capacity_source']}))
                           or None)
        site = {
            'id': s['id'], 'name': s['name'],
            'capacity': site_capacity, 'capacity_source': site_source,
            'in_use': sum(q['in_use'] for q in queues),
            'status': (_primary_queue(queues) or {}).get('status', 'off'),
            'health': {'level': _worst(q['health']['level'] for q in queues),
                       'parts': {q['id']: q['health']['level'] for q in queues}},
            # a site's links are those of its busiest live queue: for the
            # OSG pool, the queue production runs on
            'links': (dict(_primary_queue(queues)['links'])
                      if queues else {'panda_queue': None}),
            'queues': queues,
            'execute_sites': [],
        }
        if s.get('execute_sites'):
            site['fair_share'] = (pool or {}).get('fair_share')
            live = [q['id'] for q in queues if q['status'] == 'live']
            if live:
                site['execute_sites'] = b.part('execute_sites', lambda: b.execute_sites(live), [])
        sites.append(site)

    site_of = {q['id']: s['id'] for s in sites_cfg for q in s.get('queues', [])}
    trend = b.part('trend_series', lambda: _trend_series(sites), None)
    storage = b.part('storage', lambda: b.storage(
        site_of, edges=trend['edges'] if trend else None,
        running=b.part('production_running', b.production_running, None)), [])

    ready = b.part('ready_tasks', lambda: _ready_tasks(), None)
    released = b.part('released', lambda: _released(b.hour_ago), None)
    front = {
        'ready_tasks': ready, 'released_1h': released,
        'enabled': cfg.get('front.enabled'), 'mode': cfg.get('front.mode'),
        'jedi_throttled': cfg.get('front.jedi_throttled'),
        'link': f'{PUBLIC}/panda/front/#ready',
        **(b.part('front_board', lambda: _front_board(ready, released), None) or {}),
    }

    alarms = b.part('alarms', b.production_alarms, [])
    site_name = {q['id']: short_name(s.get('name') or s['id'])
                 for s in sites_cfg for q in s.get('queues', [])}
    live = b.part('live', _live_records, None)
    if live is not None:
        live['summary'] = b.part('live_summary', lambda: b.live_summary(site_name), None)
    record = {
        'schema': SCHEMA,
        'observed_at': b.now.isoformat(),
        'units': {'capacity': 'cores', 'core_hours': 'core-hours in the last hour'},
        'pressure_front': front,
        'sites': sites,
        'storage': storage,
        'report': {'text': _report_text(front, sites, storage),
                   'items': _drift_items(drift) + _report_items(
                       front, sites, storage, alarms,
                       b.part('assessment', _assessment_freshness, None))
                   + b.part('notices', _notice_items, []),
                   'assessment': b.part('daily_assessment', _latest_daily_assessment, None)},
        'live': live,
        'tasks': b.part('tasks', lambda: b.floor_tasks(site_name, alarms, site_of), None),
        'paused': b.part('paused', lambda: b.paused_tasks(site_name), None),
        'completed': b.part('completed', lambda: b.completed_tasks(site_name), None),
        'physics': b.part('physics', lambda: _physics_panel(b.now), None),
        'arrivals': b.part('arrivals', lambda: b.pc_arrivals(site_name), None),
        'trends': b.part('trends', lambda: _trends(trend), None),
        'errors': b.errors,
    }
    record['build_seconds'] = round(time.monotonic() - t0, 2)
    return record


def _physics_panel(now):
    from .physics_live import panel  # the page imports this module's helpers
    return panel(now, PUBLIC)


def _ready_tasks():
    with connections['default'].cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM pcs_prod_task WHERE overrides ? 'queued'")
        return int(cursor.fetchone()[0])


def _front_board(ready, released):
    """What the pressure-front pillar shows on hover and opens on click
    (Torre Wenaus, 2026-10-22): the ready buffer task by task, in each
    queue's feed order, and each production queue's latest decision, from
    the state the front's cycle stored (cached product ``front_state``)."""
    from monitor_app.models import CachedProduct
    from swf_epicprod.front import STATE_KEY, closed_queues

    row = CachedProduct.objects.filter(key=STATE_KEY).first()
    state = (row.value if row else None) or {}
    closed = closed_queues()
    items = []
    for queue, entries in (state.get('backlog') or {}).items():
        for order, e in enumerate(entries or [], 1):
            items.append({
                'task': e.get('task'), 'queue': None if queue == 'unplaced' else queue,
                'order': order, 'kind': e.get('kind'), 'by_hand': bool(e.get('hand')),
                'priority': e.get('level'), 'jobs': e.get('rows'),
                'eligible': not e.get('problems') and queue not in closed,
                'problems': list(e.get('problems') or [])
                + ([f'queue closed: {closed[queue]}'] if queue in closed else []),
                'link': f"{PUBLIC}/pcs/tasks/{e.get('task')}/"})
    queues = []
    for name, d in (state.get('queues') or {}).items():
        queues.append({
            'queue': name, 'state': d.get('state'), 'reason': d.get('reason'),
            'committed_h': d.get('committed_h'), 'h_low': d.get('h_low'),
            'h_high': d.get('h_high'), 'running': d.get('running'),
            'ready_total': d.get('ready_total'), 'ready_eligible': d.get('ready_eligible'),
            'last_feed_age_h': d.get('last_feed_age_h'), 'closed': name in closed})
    lines = [f"{ready if ready is not None else '?'} tasks ready, "
             f"{released if released is not None else '?'} released in the last hour"]
    for q in queues:
        waiting = [i for i in items if i['queue'] == q['queue']]
        if not waiting and q['closed']:
            continue
        lines.append(
            f"{short_name(q['queue'])}: {q['state'] or '?'}"
            + (f", {q['committed_h']:.1f} h committed of {q['h_low']:g}-{q['h_high']:g} h"
               if isinstance(q['committed_h'], (int, float)) and q['h_low'] is not None else '')
            + (f"; {len(waiting)} ready, next {waiting[0]['task']}" if waiting else '')
            + (' (closed)' if q['closed'] else ''))
    decided = {q['queue'] for q in queues}
    for queue in dict.fromkeys(i['queue'] for i in items if i['queue'] not in decided):
        waiting = [i for i in items if i['queue'] == queue]
        lines.append(f"{short_name(queue) or 'no queue yet'}: {len(waiting)} ready, next {waiting[0]['task']}"
                     + (' (queue closed, held)' if queue in closed else ''))
    return {'items': items, 'queues': queues, 'cycle_at': state.get('cycle_at'),
            'detail': '. '.join(lines) + '.'}


def _released(since):
    from monitor_app.models import AppLog
    return AppLog.objects.filter(app_name='epicprod', timestamp__gte=since,
                                 extra_data__action='front_decision',
                                 extra_data__outcome='fed').count()


def _fair_share_notice(share, link):
    """The notice shared by every display of the pool's fair-share state."""
    if not share or not share.get('limited'):
        return None
    pools = ' and '.join(share.get('pools') or ['Pool'])
    cycle = share.get('cycle_at')
    when = ''
    if cycle:
        try:
            at = datetime.fromisoformat(cycle.replace('Z', '+00:00'))
            when = f" ({at.astimezone(ZoneInfo('America/New_York')):%Y-%m-%d %H:%M:%S} ET)"
        except (TypeError, ValueError):
            logger.warning('Unusable fair-share cycle time: %r', cycle)
    # Informational: the pool holding us at our share is OSG's normal mode
    # (Torre Wenaus, 2026-10-28), not a warning, and never colours OSG.
    return {
        'text': 'fair share limited', 'level': 'grey', 'link': link,
        'detail': (f'{pools}: fair-share limit reached in the last reported '
                   f'negotiation cycle{when}. Existing pilots keep their slots; '
                   'later cycles may grant more.'),
    }


def _fair_share(negotiators, age_seconds):
    """Whether a pool's negotiator held our OSG submitter at its
    fair-share limit in its last cycle, from the submit host reporter's
    record (docs/OSG_SUBMIT_REPORTER.md).
    None when the record lacks the reading or is stale."""
    if (not isinstance(negotiators, dict) or not negotiators.get('negotiators')
            or age_seconds is None or age_seconds > REPORT_STALE_SECONDS):
        return None
    held = [n for n in negotiators['negotiators'] if n.get('share_limited')]
    return {'limited': bool(held),
            'pools': sorted({short_name(n['pool']) for n in held}),
            'cycle_at': max((n['cycle_at'] for n in held if n.get('cycle_at')), default=None),
            'unread': sorted({short_name(p) for p in negotiators.get('errors') or {}})}


def _queue_drift():
    """Where a host's copy of a queue's status disagrees with the queue
    registry, from the host reporters' records (swf-epicprod
    docs/QUEUE_REGISTRY.md, The drift check)."""
    from monitor_app.host_reports import latest
    from swf_epicprod import queues as registry
    return registry.drift({key: latest(key) for key in registry.drift_reports()})


def _drift_items(drift):
    """One red report line per disagreement: the copy must be put right."""
    return [{'level': 'red', 'key': f"drift:{d['queue']}:{d['copy']}",
             'text': (f"Queue drift, {d['queue']}: {d['copy']} holds {d['holds']}, "
                      f"the queue registry says {d['expected']}"),
             'link': f'{PUBLIC}/panda/front/'} for d in drift or []]


def _report_text(front, sites, storage):
    lines = []
    ready, released = front.get('ready_tasks'), front.get('released_1h')
    lines.append(f"Pressure front: {ready if ready is not None else '?'} tasks ready, "
                 f"{released if released is not None else '?'} released in the last hour.")
    for s in sites:
        live = [q for q in s['queues'] if q['status'] == 'live']
        if not live:
            continue
        running = sum(q['running'] for q in live)
        fin = sum(q['finished_1h'] for q in live)
        fail = sum(q['failed_1h'] for q in live)
        queued = sum(q['queued'] for q in live)
        lines.append(f"{s['name']}: {running} running, {queued} queued; last hour "
                     f"{fin} finished, {fail} failed ({s['health']['level']}).")
        for q in live:
            for name, p in q['health']['parts'].items():
                if p['level'] in ('amber', 'red'):
                    lines.append(f"  {q['id']} {name} {p['level']}: {p['note']}")
    off = [s['name'] for s in sites if not any(q['status'] == 'live' for q in s['queues'])]
    if off:
        lines.append(f"Off or not yet built: {', '.join(off)}.")
    for st in storage:
        for name, p in st['health']['parts'].items():
            if p['level'] in ('amber', 'red'):
                lines.append(f"{st['name']} {name} {p['level']}: {p['note']}")
    return '\n'.join(lines)


# What a front decision means, in the words CONTINUOUS_PRODUCTION.md gives
# its states and reason codes, with the level the report shows it at.
FRONT_STATES = {
    'supplied': ('green', 'enough work queued, nothing to feed'),
    'fed': ('green', 'fed a task in its last cycle'),
    'awaiting_observation': ('grey', 'waiting for its last submission to activate'),
    'degraded': ('red', 'holds new releases, a gate is red'),
    'half_open': ('amber', 'trying one task after a gate cleared'),
    'held': ('grey', 'held'),
    'oversize': ('amber', 'the next task alone is too large, waiting for the operator'),
    'no_work': ('amber', 'no eligible task in the ready buffer'),
}
FRONT_REASONS = {
    'queue_off': 'its feed is off', 'front_off': 'the front is off',
    'queue_exempt': 'its own feeder supplies it',
    'declared': 'a declared downtime', 'would_exceed_high': 'a feed would pass the high mark',
    'task_cap': 'the task cap', 'job_cap': 'the job cap',
    'unsized_task': 'a task that cannot be sized', 'no_calibration': 'no calibration yet',
    'canary': 'the canary is failing', 'burn_through': 'jobs burning through',
    'failure_window': 'the failure rate over its threshold', 'credential': 'a credential',
    'regulator_unverified': "JEDI's job throttler not seen deciding",
}
PART_NAMES = {'prod_activity': 'jobs', 'canary': 'canary',
              'snapper_errors': 'failures', 'pilot_supply': 'pilot supply'}
LEVEL_ORDER = {'red': 0, 'amber': 1, 'grey': 2, 'green': 3}
# The alarm engine's titles: 'task 40962 (failed) final-failure rate 100.0% —
# <task name>'.
TASK_ALARM_RE = re.compile(r'^task (\d+) \(([^)]*)\) final-failure rate ([\d.]+%) — (.*)$')
# A ping event's title as the engine first recorded it (swf_alarms pings.py).
DUE_RE = re.compile(r'^(?:due in \d+ days?|due today|overdue by \d+ days?) '
                    r'\((\d{4}-\d\d-\d\d)\): (.*)$')


def _active_alarms():
    """The alarm engine's events not cleared (docs/alarms.md)."""
    from monitor_app.alarms_data import CONTEXT_NAME
    from monitor_app.models import Entry
    rows = (Entry.objects.filter(context_id=CONTEXT_NAME, kind='event',
                                 archived=False, deleted_at__isnull=True)
            .order_by('-timestamp_created')[:500])
    return [{'id': str(e.id), 'title': e.title or (e.data or {}).get('subject') or '',
             'severity': (e.data or {}).get('severity') or 'alarm',
             'dedupe_key': (e.data or {}).get('dedupe_key') or '',
             'queue': (e.data or {}).get('queue'), 'host': (e.data or {}).get('host'),
             'content': e.content or ''}
            for e in rows if (e.data or {}).get('clear_time') is None]


def _down_queues(alarms):
    """{queue: (stall alarm, certificate alarm or None)}: the queues the
    queue_stalled alarm finds taking no work. The certificate alarm is the
    expired one of the compute element the newest pilot failure names."""
    expired = [a for a in alarms or [] if a.get('host')
               and str(a.get('dedupe_key')).startswith('cert:')
               and a['dedupe_key'].endswith(':expired')]
    return {a['queue']: (a, next((c for c in expired if c['host'] in a.get('content', '')), None))
            for a in alarms or []
            if a.get('queue') and str(a.get('dedupe_key')).startswith('queue_stalled:')}


def _assessment_freshness():
    """Whether the scheduled campaign assessments arrived (the System
    page's campaign-assessments row). The verdicts themselves are held
    by corun-ai, which this DB-only build does not call."""
    from swf_epicprod.assessment.freshness import assessment_freshness
    status, summary, _data = assessment_freshness()
    return {'status': status, 'summary': summary}


def _latest_daily_assessment():
    """The current campaign's newest daily assessment (swf-epicprod
    EPICPROD_ASSESSMENTS.md), from its ``assessment_register`` record: the
    verdict, the verdict as a health level, and the assessment's page. The
    dailies of the current and the earlier campaign register seconds apart,
    so the newest of any campaign is the earlier one's as often as not
    (Torre Wenaus, 2026-12-27: the dashboard read attention from campaign
    26.07 while 26.12 read ok). The newest of any campaign stands in only
    when the current campaign has none."""
    from monitor_app.models import AppLog
    from pcs.models import Campaign
    from swf_epicprod.assessment.freshness import DAILY_KINDS
    dailies = AppLog.objects.filter(app_name='epicprod', extra_data__action='assessment_register',
                                    extra_data__subject_type='campaign',
                                    extra_data__assessment_kind__in=DAILY_KINDS)
    rec = None
    current = Campaign.objects.filter(lifecycle='current').values_list('name', flat=True).first()
    if current:
        rec = (dailies.filter(extra_data__subject_key=current)
               .order_by('-timestamp').values('timestamp', 'extra_data').first())
    if not rec:
        rec = dailies.order_by('-timestamp').values('timestamp', 'extra_data').first()
    if not rec:
        return None
    x = rec['extra_data'] or {}
    path = x.get('url') or x.get('report_path')
    verdict = x.get('verdict') or ''
    return {'verdict': verdict, 'level': VERDICT_LEVELS.get(verdict, 'grey'),
            'at': rec['timestamp'].isoformat(),
            'link': f'{PUBLIC}{path}' if path else None,
            'campaign': x.get('subject_key'), 'title': x.get('report_title'),
            'narration': x.get('narration')}


def _live_hours(key, default):
    """How long an INFO record of one kind stays on the epicprod-live
    screen, SysConfig ``key``: ``comp.live.move_hours`` for a task Move,
    ``comp.live.whats_new_hours`` for an item added to What's new."""
    from monitor_app.models import SysConfig
    value = SysConfig.get_setting(key, default)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return value
    logger.warning('%s %r is not a number of hours; using %s', key, value, default)
    return default


def _move_detail(extra, at, task_name):
    """A Move's detail on the screen: the task, its route, who asked and
    why (live_curated.task_operation_who_why), and its state unless done."""
    from monitor_app.live_curated import task_operation_who_why
    who, why = task_operation_who_why(extra, at)
    text = (f"{short_name(extra.get('previous_site')) or '?'} to "
            f"{short_name(extra.get('site')) or '?'}, by {who}")
    if why:
        text += f': {why}'
    if extra.get('outcome') != 'ok':
        text += f"; {extra.get('reason') or extra.get('outcome')}"
    return f'{task_name}: {text}' if task_name else text


def _live_records():
    """The epicprod-live screen: the newest warning and error records of
    the live stream, the logs page's live view (ACTION_STREAM.md), each
    with its own page, a production finding at INFO, a task Move at INFO
    for ``comp.live.move_hours``, and an item added to What's new at INFO
    for ``comp.live.whats_new_hours``.
    The room reads the record anonymously and the logs page is behind the
    login wall, so the records ride here. The floor is live now: records
    from the window only, a node guard trip only for a node new to the
    blacklist, and off it a record a ``live_cleared`` record names, a
    failure whose action has since run ok, and a record a later one on its
    subject supersedes or repeats (COMP_SNAPSHOT.md, Live)."""
    from django.db.models import Q
    from monitor_app.epicprod_logging import EPICPROD_APP_NAME, live_stream_q
    from monitor_app.live_notices import (FAILURE_OUTCOMES, board_text, failure_key,
                                         site_node_guard_fields)
    from monitor_app.models import AppLog
    cleared = set()
    for ids in (AppLog.objects
                .filter(app_name=EPICPROD_APP_NAME,
                        extra_data__action='live_cleared')
                .values_list('extra_data__cleared_ids', flat=True)):
        cleared.update(int(i) for i in ids or ())
    moves_since = timezone.now() - timedelta(
        hours=_live_hours('comp.live.move_hours', LIVE_MOVE_HOURS))
    whats_new_since = timezone.now() - timedelta(
        hours=_live_hours('comp.live.whats_new_hours', LIVE_WHATS_NEW_HOURS))
    rows = (AppLog.objects.filter(live_stream_q())
            .filter(Q(levelname__in=LIVE_LEVELS)
                    | Q(levelname='INFO', extra_data__action='production_finding')
                    | Q(levelname='INFO', timestamp__gte=moves_since,
                        extra_data__action='panda_task_operation',
                        extra_data__operation='reassign')
                    | Q(levelname='INFO', timestamp__gte=whats_new_since,
                        extra_data__action='whats_new_create'))
            .exclude(id__in=cleared)
            .order_by('-timestamp')
            .values('id', 'timestamp', 'levelname', 'message', 'instance_name',
                    'extra_data'))
    cutoff = timezone.now() - timedelta(hours=LIVE_WINDOW_H)
    ranks = None
    last_ok = {}
    shown = set()
    items = []
    for r in _pages(rows):
        if r['timestamp'] < cutoff:
            break
        extra = r['extra_data'] or {}
        # A node guard trip is news only for a node not already on the
        # blacklist; a re-trip from half open is a node the floor knows.
        if (extra.get('action') == 'node_guard_decision'
                and extra.get('old_state') not in (None, '', 'clear')):
            continue
        subject = _subject(r['instance_name'], extra)
        if subject in shown:
            continue
        if str(extra.get('outcome') or '') in FAILURE_OUTCOMES:
            key = failure_key(r['instance_name'], extra)
            if key not in last_ok:
                last_ok[key] = _last_ok(r['instance_name'], extra, key)
            if last_ok[key] and last_ok[key] > r['timestamp']:
                continue
        if _superseded(r['instance_name'], extra, r['timestamp']):
            continue
        shown.add(subject)
        if extra.get('action') == 'node_guard_decision':
            if ranks is None:
                from monitor_app.panda.node_guard import exclusion_ranks
                try:
                    ranks = exclusion_ranks()
                except Exception:
                    logger.exception('live screen: node guard blacklist unreadable')
                    ranks = {}
            extra = site_node_guard_fields(extra, ranks)
        title, detail = board_text(r['message'], extra)
        if extra.get('action') == 'panda_task_operation' and extra.get('operation') == 'reassign':
            detail = _move_detail(extra, r['timestamp'], extra.get('task_name') or '')
        items.append({'id': r['id'], 'at': r['timestamp'].isoformat(),
                      'level': r['levelname'], 'title': title, 'detail': detail,
                      'link': f"{PUBLIC}/logs/{r['id']}/"})
    return {'link': f'{PUBLIC}/logs/epicprod-live/',
            'numbering': 'site', 'items': items, 'hours': LIVE_WINDOW_H,
            'counts': _live_counts(cutoff)}


def _live_counts(cutoff):
    """The live stream's records since ``cutoff`` at INFO, WARNING and
    ERROR, zero included, each with the logs page's list of exactly those
    records (COMP_SNAPSHOT.md, Live)."""
    from django.db.models import Count
    from monitor_app.epicprod_logging import live_stream_q
    from monitor_app.models import AppLog
    levels = ('INFO', 'WARNING', 'ERROR')
    found = dict(AppLog.objects.filter(live_stream_q(), timestamp__gte=cutoff,
                                       levelname__in=levels)
                 .values_list('levelname').annotate(n=Count('id')))
    return [{'level': level, 'count': found.get(level, 0),
             'link': (f'{PUBLIC}/logs/?app_name=epicprod&live=1&levelname={level}'
                      f'&hours={LIVE_WINDOW_H}')}
            for level in levels]


def _coverage_gaps(scope, start):
    """Snapper's own record of the spans its collection missed since
    ``start``, ``[(gap start, gap end)]``: each gap a recovering snap closed
    (one whose start is unknown runs from the snap before it), and the open
    gap the capture cursor holds, to now."""
    from django.db.models import Q
    from snapper_ai.models import CaptureCursor, SystemSnap

    gaps = []
    rows = (SystemSnap.objects.filter(scope=scope, snap_time__gte=start)
            .filter(Q(recovered_gap_started_at__isnull=False)
                    | ~Q(recovered_gap_start_unknown=False))
            .values_list('snap_time', 'recovered_gap_started_at',
                         'recovered_gap_start_unknown'))
    for snap_time, gap_start, unknown in rows:
        if gap_start is None or unknown is not False:
            before = (SystemSnap.objects.filter(scope=scope, snap_time__lt=snap_time)
                      .order_by('-snap_time').values_list('snap_time', flat=True).first())
            gap_start = before or start
        gaps.append((gap_start, snap_time))
    cursor = CaptureCursor.objects.filter(scope=scope).first()
    if cursor is not None and cursor.coverage_gap_started_at:
        gaps.append((cursor.coverage_gap_started_at, timezone.now()))
    return sorted(gaps)


def _trend_series(sites):
    """The floor's trend record (COMP_SNAPSHOT.md, Trends): the Snapper
    Site view's series product for the floor's live queues, with the axis
    of 48 whole quarter-hour bins ending at or before the product's own
    newest sample, and Snapper's coverage gaps over it. The task board's
    output flow shares the axis. None when no queue is live or the product
    holds no sample."""
    from snapper_ai.products import series_product

    live = [(s, [q['id'] for q in s['queues'] if q['status'] != 'not_built'])
            for s in sites]
    live = [(s, queues) for s, queues in live if queues]
    if not live:
        return None
    product = series_product('epicprod', 'site', window='24h',
                             selection=','.join(q for _, qs in live for q in qs))
    curves = product.get('curves') or {}

    def stamps(cid):
        return [datetime.fromisoformat(x) for x, _ in
                (curves.get(cid) or {}).get('points') or []]

    # Each sample of a queue's PanDA state carries its finished counter, so
    # the counter's stamps are the queue's sample times.
    samples = {q: stamps(f'sjfw_{q}') for _, qs in live for q in qs}
    newest = max((x[-1] for x in samples.values() if x), default=None)
    if newest is None:
        return None
    step_s = TREND_BIN_MINUTES * 60
    bins = TREND_HOURS * 60 // TREND_BIN_MINUTES
    aligned = datetime.fromtimestamp(newest.timestamp() // step_s * step_s, dt_timezone.utc)
    edges = [aligned - timedelta(seconds=step_s * k) for k in range(bins, -1, -1)]
    gaps = [g for g in _coverage_gaps('epicprod', edges[0]) if g[1] >= edges[0]]
    return {'live': live, 'curves': curves, 'samples': samples, 'newest': newest,
            'edges': edges, 'gaps': gaps}


def _trends(series):
    """The floor's trend plots (COMP_SNAPSHOT.md, Trends): per site with a
    live queue, on the trend record's axis, running and queued jobs at each
    bin's end and jobs finished and failed in the bin, summed over the
    site's live queues. A value is read at the queue's newest sample at or
    before the edge: a job state absent from that sample was zero then (the
    PanDA state lists only the states that hold jobs), and a sample older
    than TREND_STALE_MINUTES before the edge, or an edge inside a coverage
    gap, gives null, never a value carried forward. Finished and failed
    count up, so a bin's ended jobs are the difference of the count at its
    two ends, exact across a gap inside the bin, null where an end is
    unknown. The series rebases those counters by summing their nonnegative
    increments, so a raw counter reset reads as no increment, not as a
    detectable fall. A queue with no sample is null throughout."""
    from bisect import bisect_right

    from monitor_app.panda.census import NOT_STARTED
    from snapper_ai.models import CurrentComponent

    if series is None:
        return None
    curves, samples, edges, gaps = (series['curves'], series['samples'],
                                    series['edges'], series['gaps'])
    stale = timedelta(minutes=TREND_STALE_MINUTES)

    def values(cid):
        return {datetime.fromisoformat(x): v for x, v in
                (curves.get(cid) or {}).get('points') or []}

    def at_edges(q, cid, absent_is_zero):
        """The curve at each edge, from the queue's newest sample at or
        before it."""
        times = samples.get(q) or []
        by_time = values(cid)
        out = []
        for edge in edges:
            i = bisect_right(times, edge)
            if not i or edge - times[i - 1] > stale or any(a <= edge <= b for a, b in gaps):
                out.append(None)
                continue
            v = by_time.get(times[i - 1])
            out.append(v if v is not None else (0 if absent_is_zero else None))
        return out

    def total(rows):
        return [None if any(v is None for v in col) else sum(col) for col in zip(*rows)]

    def ended(counts):
        # The counters are cumulative: a gap inside a bin loses none of its
        # ended jobs while the count at both ends is known. The series has
        # already rebased them (nonnegative increments), so b < a cannot
        # occur from a reset; it is guarded, not relied on.
        return [None if a is None or b is None or b < a else round(b - a)
                for a, b in zip(counts, counts[1:])]

    def known_sum(xs):
        return None if any(v is None for v in xs) else sum(xs)

    def num(v):
        return 'unknown' if v is None else f'{v:,}'

    hour = 60 // TREND_BIN_MINUTES
    to = edges[-1].astimezone(ZoneInfo('America/New_York')).strftime('%H:%M')
    out = []
    for site, queues in series['live']:
        running = total([at_edges(q, f'sj_{q}_running', True) for q in queues])[1:]
        cores = total([at_edges(q, f'sjc_{q}', False) for q in queues])[1:]
        queued = total([at_edges(q, f'sj_{q}_{s}', True) for q in queues
                        for s in NOT_STARTED])[1:]
        finished = ended(total([at_edges(q, f'sjfw_{q}', False) for q in queues]))
        failed = ended(total([at_edges(q, f'sjxw_{q}', False) for q in queues]))
        name = short_name(site['name'])
        detail = (f'{name} at {to} ET: {num(cores[-1])} cores in {num(running[-1])} running jobs, {num(queued[-1])} queued jobs; '
                  f'{num(known_sum(finished[-hour:]))} finished, '
                  f'{num(known_sum(failed[-hour:]))} failed in the hour before')
        out.append({'id': site['id'], 'name': name, 'running': running,
                    'cores': cores,
                    'queued': queued, 'finished': finished, 'failed': failed,
                    'detail': detail})
    panda = CurrentComponent.objects.filter(scope='epicprod', name='panda').first()

    def iso(x):
        return x.astimezone(dt_timezone.utc).isoformat() if x else None

    return {
        'window_hours': TREND_HOURS, 'bin_minutes': TREND_BIN_MINUTES,
        't': [iso(x) for x in edges[1:]],
        'sampled_at': iso(series['newest']),
        'source_as_of': iso(panda.source_as_of) if panda else None,
        'gaps': [[iso(a), iso(b)] for a, b in gaps],
        'sites': out,
        'link': f'{PUBLIC}/snapper/epicprod/site/',
    }


def clear_live_records(ids, reason, username, instance='mcp'):
    """Take records off the room's epicprod-live screen: one live_cleared
    action naming them and why (COMP_SNAPSHOT.md, Live). An id outside the
    epicprod stream is refused, never recorded."""
    from monitor_app.epicprod_logging import EPICPROD_APP_NAME, log_epicprod_action
    from monitor_app.models import AppLog
    ids = sorted({int(i) for i in ids or ()})
    reason = str(reason or '').strip()
    if not ids:
        raise ValueError('no record ids')
    if not reason:
        raise ValueError('a reason is required')
    found = set(AppLog.objects.filter(id__in=ids, app_name=EPICPROD_APP_NAME)
                .values_list('id', flat=True))
    unknown = [i for i in ids if i not in found]
    if unknown:
        raise ValueError(f'not epicprod records: {unknown}')
    summary = (f"cleared {len(ids)} record(s) from the epicprod-live screen: "
               f"{', '.join(str(i) for i in ids)}; {reason}")
    row_id = log_epicprod_action(instance, 'live_cleared', username=username,
                                 message=summary, cleared_ids=ids,
                                 reason=reason, summary=summary)
    if row_id is None:
        raise RuntimeError('the live_cleared record was not written')
    return {'record_id': row_id, 'cleared_ids': ids, 'reason': reason}


def _subject(instance_name, extra):
    """What a live record is about: its action on its subject, or for an
    action with no subject (a maintenance pass), the action from its
    source. The screen shows one record per subject, the newest."""
    if extra.get('subject_key'):
        return json.dumps([extra.get('action'), extra.get('subject_type'),
                           extra.get('subject_key')])
    return json.dumps([extra.get('action'), instance_name])


def _superseded(instance_name, extra, at):
    """True when a later record of the same action on the same subject
    reports another outcome: a node guard decision the node has moved on
    from, a task operation followed by another. A later record with the
    same outcome (the node guard's hourly standing record) continues it."""
    from monitor_app.epicprod_logging import EPICPROD_APP_NAME
    from monitor_app.models import AppLog
    later = AppLog.objects.filter(app_name=EPICPROD_APP_NAME, timestamp__gt=at,
                                  extra_data__action=extra.get('action'))
    if extra.get('subject_key'):
        later = later.filter(extra_data__subject_type=extra.get('subject_type'),
                             extra_data__subject_key=extra['subject_key'])
    else:
        later = later.filter(instance_name=instance_name)
    if extra.get('outcome') is not None:
        later = later.exclude(extra_data__outcome=extra['outcome'])
    return later.exists()


def _last_ok(instance_name, extra, key):
    """Time of the newest ok record carrying a failure's identity
    (live_notices.failure_key), or None: the recovery the epicprod-live
    channel announces."""
    from monitor_app.epicprod_logging import EPICPROD_APP_NAME
    from monitor_app.live_notices import failure_key
    from monitor_app.models import AppLog
    oks = AppLog.objects.filter(app_name=EPICPROD_APP_NAME,
                                instance_name=instance_name,
                                extra_data__action=extra.get('action'),
                                extra_data__outcome='ok')
    for field in ('subject_type', 'subject_key', 'source', 'operation'):
        if extra.get(field) is not None:
            oks = oks.filter(**{f'extra_data__{field}': extra[field]})
    for ok in _pages(oks.order_by('-timestamp').values('timestamp', 'extra_data')):
        if failure_key(instance_name, ok['extra_data'] or {}) == key:
            return ok['timestamp']
    return None


def _pages(queryset, size=100):
    """Rows of an ordered queryset in LIMIT/OFFSET pages: each page is an
    index scan, where a server-side cursor plans a sort of the whole set."""
    start = 0
    while True:
        page = list(queryset[start:start + size])
        yield from page
        if len(page) < size:
            return
        start += size


def _jlab_pending():
    """What JLab Rucio is still owed: the failover stash's entries not yet
    home, from the drain's own record (the cached product ``stash_state``,
    swf-epicprod RUCIO_FAILOVER_STASH.md), and the registrations the
    registrar's last pass deferred, from its action record."""
    from monitor_app.models import AppLog, CachedProduct
    with connections['default'].cursor() as cursor:
        # counted in the database: after an outage the stash holds tens of
        # thousands of entries
        cursor.execute(f'''
            SELECT value ->> 'built_at',
                   (SELECT COUNT(*) FROM jsonb_array_elements(
                      CASE WHEN jsonb_typeof(value -> 'entries') = 'array'
                           THEN value -> 'entries' ELSE '[]'::jsonb END) e
                     WHERE e ->> 'outcome' IS DISTINCT FROM 'home')
            FROM {CachedProduct._meta.db_table} WHERE key = 'stash_state' ''')
        row = cursor.fetchone()
    stash, stash_at = (int(row[1]), row[0]) if row else (None, None)
    rec = (AppLog.objects.filter(app_name='epicprod', extra_data__action='registrar',
                                 extra_data__has_key='deferred')
           .order_by('-timestamp').values('timestamp', 'extra_data').first())
    deferred = int(rec['extra_data'].get('deferred') or 0) if rec else None
    known = [n for n in (stash, deferred) if n is not None]
    times = [t for t in (stash_at, rec['timestamp'].isoformat() if rec else None) if t]
    return {'pending': sum(known) if known else None,
            'parts': {'stash': stash, 'registrar': deferred},
            'at': min(times) if times else None}


def _log_pending():
    """The logs pilots held in the stage-out bucket that are not yet in BNL
    Rucio, from the hourly log-rescue pass's record: those held over its
    window less those it moved (swf-epicprod LOG_STAGEOUT_FALLBACK.md,
    Recovery)."""
    from monitor_app.models import AppLog
    rec = (AppLog.objects.filter(app_name='epicprod', extra_data__action='log_rescue',
                                 extra_data__has_key='held')
           .order_by('-timestamp').values('timestamp', 'extra_data').first())
    if not rec:
        return None
    held = int(rec['extra_data'].get('held') or 0)
    moved = int(rec['extra_data'].get('moved') or 0)
    return {'pending': max(0, held - moved), 'parts': {'held': held, 'moved': moved},
            'at': rec['timestamp'].isoformat()}


def _storage_capacity():
    """Each JLab disk RSE's usage against the production account's limit,
    from the latest storage component (swf-epicprod STORAGE.md, per RSE
    capacity), and the production output RSE's alone."""
    from monitor_app.snapper_storage import _current_data
    data = _current_data()
    if not data:
        raise LookupError('no storage component published')
    rses = []
    for name, r in sorted((data.get('rses') or {}).items()):
        c = (r or {}).get('capacity') or {}
        # the fraction is the account's usage over its limit where the
        # account figure is present, else the RSE-wide usage
        account = c.get('account_used') is not None
        rses.append({'id': name.lower(), 'name': name, 'type': (r or {}).get('type'),
                     'used_bytes': c.get('account_used') if account else c.get('used'),
                     'limit_bytes': c.get('limit'), 'fraction': c.get('fraction'),
                     'files': c.get('account_files') if account else c.get('files'),
                     'as_of': c.get('as_of')})
    output = next(({'rse': r['name'], 'used_bytes': r['used_bytes'], 'limit_bytes': r['limit_bytes'],
                    'fraction': r['fraction'], 'as_of': r['as_of']}
                   for r in rses if r['name'] == OUTPUT_RSE), None)
    if output:
        output['fill'] = _storage_fill(rses)
    return {'output': output, 'rses': rses, 'science': _science_capacity(rses)}


def _science_capacity(rses):
    """Usage and quota of the two laboratories' stores together; no figure
    when either has none, since a partial sum would read as the total."""
    stores = [r for r in rses if r['name'] in SCIENCE_RSES
              and r['used_bytes'] is not None and r['limit_bytes']]
    if len(stores) < len(SCIENCE_RSES):
        return None
    used, limit = (sum(r[k] for r in stores) for k in ('used_bytes', 'limit_bytes'))
    return {'used_bytes': used, 'limit_bytes': limit, 'fraction': round(used / limit, 4),
            'fill': _storage_fill(rses),
            'stores': [{k: r[k] for k in ('name', 'used_bytes', 'limit_bytes', 'fraction', 'as_of')}
                       for r in stores]}


# A major store holds at least this share of the science data; the science
# storage figure is amber when one is STORE_AMBER full, red at STORE_RED
# (Torre Wenaus, 2026-10-29: "yellow when a major underlying store is 88%+,
# red at 94%+").
STORE_MAJOR_SHARE, STORE_AMBER, STORE_RED = 0.10, 0.88, 0.94


def _storage_fill(rses):
    """The fullest major store and its level: red, amber or green."""
    held = [r for r in rses if r['used_bytes'] and r['fraction'] is not None]
    total = sum(r['used_bytes'] for r in held)
    major = [r for r in held if total and r['used_bytes'] / total >= STORE_MAJOR_SHARE]
    if not major:
        return None
    fullest = max(major, key=lambda r: r['fraction'])
    level = ('red' if fullest['fraction'] >= STORE_RED
             else 'amber' if fullest['fraction'] >= STORE_AMBER else 'green')
    return {'level': level, 'rse': fullest['name'], 'fraction': fullest['fraction']}


FEED_SWITCH_REASONS = ('queue_off', 'queue_exempt')
ET = ZoneInfo('America/New_York')


def _subject_name(site, queue, live):
    """How a report line names what it is about: the site's display name,
    or the queue's short name where the site has more than one live queue."""
    return (short_name(site.get('name') or site['id']) if len(live) <= 1
            else short_name(queue['id']))


def _when(at):
    """An ISO time as the report shows it, Eastern: '10/28 06:05 ET'."""
    if not at:
        return ''
    try:
        t = datetime.fromisoformat(str(at).replace('Z', '+00:00'))
    except ValueError:
        return str(at)
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt_timezone.utc)
    return f'{t.astimezone(ET):%m/%d %H:%M} ET'


def _account(when, by):
    """' (10/28 06:05 ET, swf-1)': when and who, as far as recorded."""
    bits = [b for b in (_when(when), by) if b]
    return f" ({', '.join(bits)})" if bits else ''


def _site_state_items(value, cfg):
    """Every state a site is in, as report lines with who, when and why
    (COMP_SNAPSHOT.md, Report; Torre Wenaus, 2026-10-28: "absolute reported
    accountability in why a site is in the states it is in"), from the
    current settings: a front feed off or exempt and a core limit. Paused
    tasks are on the site's card (``_site_paused``). OSG's fair-share limit
    is routine and has no line (Torre Wenaus, 2026-12-22)."""
    items = []
    for site in value.get('sites') or []:
        live = [q for q in site.get('queues', []) if q.get('status') == 'live']
        for q in live:
            if q.get('front') is None:
                continue        # not a queue the front regulates
            base = f"front.queue.{q['id']}"
            if cfg.get(f'{base}.feed') is True:
                continue
            subject = _subject_name(site, q, live)
            account = _account(cfg.get(f'{base}.feed_set_at'), cfg.get(f'{base}.feed_set_by'))
            exempt, off = cfg.get(f'{base}.feed_exempt'), cfg.get(f'{base}.feed_off_reason')
            if exempt:
                items.append({'level': 'grey', 'site': site['id'], 'link': f'{PUBLIC}/panda/front/',
                              'key': f"feed_exempt:{q['id']}",
                              'text': f'{subject} front EXEMPT{account}: {exempt}'})
            else:
                items.append({'level': 'red', 'site': site['id'], 'link': f'{PUBLIC}/panda/front/',
                              'key': f"feed_off:{q['id']}",
                              'text': (f'{subject} front feed OFF{account}: {off}' if off else
                                       f'{subject} front feed OFF: no reason recorded')})
        for control in (site.get('worker_limit') or {}).get('controls') or []:
            subject = _subject_name(site, {'id': control['queue']}, live)
            cores = (f"{control['core_limit']:,} cores" if control.get('core_limit') is not None
                     else f"{control.get('limit')} allocations")
            # A limit with its reason is a setting, not a fault.
            items.append({'level': 'grey' if control.get('reason') else 'red',
                          'site': site['id'], 'key': f"limit:{control['queue']}",
                          'link': (site.get('links') or {}).get('panda_queue'),
                          'text': (f'{subject} core limit {cores}'
                                   f"{_account(control.get('at'), control.get('by'))}: "
                                   f"{control.get('reason') or 'no reason recorded'}")})
        # A whole-node queue past its node ceiling (Torre Wenaus, 2026-10-28:
        # "5 IS OUR MAX"): the Harvester limit is the ceiling's enforcement,
        # this line its check.
        ceilings = _node_ceilings()
        for q in site.get('queues', []):
            w = q.get('workers_now') or {}
            nodes = int(w.get('running') or 0) + int(w.get('submitted') or 0)
            if ceilings.get(q['id']) and nodes > ceilings[q['id']]:
                items.append({'level': 'red', 'site': site['id'], 'key': f"nodes:{q['id']}",
                              'link': (site.get('links') or {}).get('panda_queue'),
                              'text': (f"{_subject_name(site, q, live)} nodes {nodes} over the "
                                       f"ceiling of {ceilings[q['id']]} ({w.get('running') or 0} "
                                       f"running, {w.get('submitted') or 0} waiting)")})
    return items


def _site_paused(value):
    """Each site's paused production tasks as ``site.paused``, {count, link,
    detail}, for its card, or None (Torre Wenaus, 2026-12-21: "for paused
    tasks, do not show them in prod now. on the queue cards"). The link
    lists the queue's paused tasks; the detail gives when, who and why."""
    paused = (value.get('paused') or {}).get('items') or []
    for site in value.get('sites') or []:
        queues = {q['id'] for q in site.get('queues', [])}
        tasks = [t for t in paused if t.get('queue') in queues]
        site['paused'] = None
        if not tasks:
            continue
        since = [datetime.fromisoformat(t['since']) for t in tasks if t.get('since')]
        query = {'status': 'paused', 'processingtype': 'epicproduction',
                 'days': max(7, (timezone.now() - min(since)).days + 1) if since else 7}
        held = {t['queue'] for t in tasks}
        if len(held) == 1:
            query['queue'] = held.pop()
        site['paused'] = {
            'count': len(tasks), 'link': f'{PUBLIC}/panda/tasks/?' + urlencode(query),
            'detail': '\n'.join(f"{t['id']} paused{_account(t.get('since'), t.get('paused_by'))}: "
                                f"{t.get('pause_reason') or 'no reason recorded'}" for t in tasks)}


NUMBERS_KEY = 'prod_now_numbers'
NUMBER_HOLD = timedelta(hours=1)
NUMBER_SEEN_REFRESH = timedelta(minutes=5)


def _stable_numbers(keys, now=None):
    """{key: (n, since)}. A Production now line's number is immutable
    (Torre Wenaus, 2026-10-28: "prod now numbering should be immutable"):
    a new line takes the next number of the PersistentState counter
    ``prod_now_line``, which only rises, so a number names one line and is
    never given to another, and the newest line has the biggest. A line
    keeps its number while it stands, and a cleared line's number stays
    held for NUMBER_HOLD, so a line that returns within it keeps it; one
    that returns later takes a new number. ``since`` is when the line first
    stood. The lines are held in the CachedProduct row NUMBERS_KEY,
    ``{key: {n, seen, since}}``, written only when it changes."""
    from django.db import transaction
    from monitor_app.models import CachedProduct, PersistentState
    now = now or timezone.now()
    with transaction.atomic():
        row, _ = CachedProduct.objects.select_for_update().get_or_create(
            key=NUMBERS_KEY, defaults={'value': {}})
        held = dict(row.value or {})
        changed = False
        # the counter's first number is above every number already held
        start = max((entry['n'] for entry in held.values()), default=0) + 1
        for key, entry in list(held.items()):
            if key not in keys and now - datetime.fromisoformat(entry['seen']) > NUMBER_HOLD:
                del held[key]
                changed = True
        for key in keys:
            if key in held:
                if now - datetime.fromisoformat(held[key]['seen']) > NUMBER_SEEN_REFRESH:
                    held[key] = dict(held[key], seen=now.isoformat())
                    changed = True
                if 'since' not in held[key]:
                    # a line numbered before its first-stood time was kept
                    held[key] = dict(held[key], since=now.isoformat())
                    changed = True
                continue
            held[key] = {'n': PersistentState.next_number('prod_now_line', start),
                         'seen': now.isoformat(), 'since': now.isoformat()}
            changed = True
        if changed:
            row.value = held
            row.save(update_fields=['value', 'updated_at'])
    return {key: (held[key]['n'], held[key]['since']) for key in keys}


# A measured quantity on a line: a percent or a byte size.
LINE_QUANTITY = re.compile(r'(?<![\w.])(\d+\.\d+)(?=\s*(?:%|[kMGTP]B\b))')


def _rounded(text):
    """A line's quantities rounded for the space the floor has (Torre Wenaus,
    2026-10-30: "round off and '.0' on 100.0 is utterly superfluous"):
    whole numbers, one decimal below 10, never a trailing .0."""
    def whole(match):
        value = float(match.group(1))
        if value >= 10:
            return str(int(value + 0.5))
        return f'{value:.1f}'.rstrip('0').rstrip('.')
    return LINE_QUANTITY.sub(whole, text)


def _numbered(items, sites):
    """The report's lines newest first, the biggest number at the top
    (Torre Wenaus, 2026-10-28: "reverse time order, which means I should
    see biggest numbers at top"), with their standing numbers
    (``_stable_numbers``), the colour carrying the level; each site's own lines as
    ``site.notices`` for its panel, and its bullet ``site.level``: the
    worst of its health, status and lines."""
    for item in items:
        item.setdefault('key', item.get('text') or '')
        item['text'] = _rounded(item.get('text') or '')
    try:
        numbers = _stable_numbers(list(dict.fromkeys(i['key'] for i in items)))
    except Exception:
        logger.exception('Production now numbers unavailable')
        numbers = {}
    for item in items:
        item['n'], item['since'] = numbers.get(item['key'], (None, None))
    # Newest first: the biggest number at the top, numbers rising with time.
    items = sorted(items, key=lambda i: (i['n'] is not None, i['n'] or 0), reverse=True)
    by_site = {}
    for item in items:
        if item.get('site'):
            by_site.setdefault(item['site'], []).append(
                {k: item.get(k) for k in ('n', 'level', 'text', 'link')})
    for site in sites:
        site['notices'] = by_site.get(site['id'], [])
        health = (site.get('health') or {}).get('level')
        if site.get('status') == 'live':
            site['level'] = _worst([health, site.get('status_level')]
                                   + [i['level'] for i in site['notices']])
        else:
            site['level'] = site.get('status_level') or health
    return items


def _guard_reason(evidence):
    """The front's task guard's trip, from its pause evidence."""
    e = evidence or {}
    if e.get('trigger') == 'consecutive':
        return f"{e.get('consecutive_failed')} jobs failed on {e.get('run_hosts')} hosts"
    if e.get('trigger'):
        return (f"{e.get('window_failed')} of {e.get('counted')} jobs failed "
                f"on {e.get('window_hosts')} hosts")
    if e.get('failed') is not None:
        return f"{e['failed']} of {int(e.get('finished') or 0) + int(e['failed'])} jobs failed"
    return None


def _pause_accounts(task_ids):
    """{jedi task id: (who, why)} from each task's latest pause made
    through our tools (PandaTaskOperation); PanDA records no reason."""
    from monitor_app.models import PandaTaskOperation
    out = {}
    if not task_ids:
        return out
    for op in (PandaTaskOperation.objects.filter(jedi_task_id__in=list(task_ids), operation='pause')
               .order_by('jedi_task_id', '-requested_at')):
        if op.jedi_task_id in out:
            continue
        evidence = op.evidence or {}
        if str(op.source or '').startswith('front_task_failure_guard'):
            out[op.jedi_task_id] = ('front task guard',
                                    _guard_reason(evidence) or evidence.get('reason'))
        else:
            out[op.jedi_task_id] = (op.requested_by or None,
                                    evidence.get('reason') or evidence.get('note'))
    # A pause with no record was made outside our tools, in PanDA itself,
    # which keeps no reason (EPICPROD_OPS.md: no pause without a reason).
    for task_id in task_ids:
        out.setdefault(task_id, ('outside our tools',
                                 'paused directly in PanDA, which records no reason'))
    return out


def _notice_items():
    """Production now lines a person put up (``prod_now_notice`` records,
    scripts/prod-now-notice.py): grey, informational, each shown for the
    hours it was given (Torre Wenaus, 2026-10-30: "add a visible prod now
    entry info level ... lifetime 24hrs")."""
    from monitor_app.epicprod_logging import EPICPROD_APP_NAME
    from monitor_app.models import AppLog
    now = timezone.now()
    items = []
    for r in (AppLog.objects
              .filter(app_name=EPICPROD_APP_NAME, extra_data__action='prod_now_notice')
              .order_by('-timestamp').values('id', 'timestamp', 'extra_data')):
        extra = r['extra_data'] or {}
        try:
            hours = float(extra.get('hours'))
        except (TypeError, ValueError):
            logger.warning('prod_now_notice %s has no number of hours', r['id'])
            continue
        if r['timestamp'] + timedelta(hours=hours) <= now or not extra.get('title'):
            continue
        items.append({'level': 'grey', 'key': f"notice:{r['id']}",
                      'text': str(extra['title']),
                      'link': extra.get('url') or f"{PUBLIC}/logs/{r['id']}/"})
    return items


def _report_items(front, sites, storage, alarms, assessment):
    """The report as items (docs/COMP_SNAPSHOT.md, Report): what the room's
    floor cannot show, each one line with a level and the page to open.
    No per-site counts: the pillars carry those."""
    items = []
    if not front.get('enabled'):
        items.append({'level': 'red', 'key': 'front:off', 'text': 'Pressure front: off, nothing is fed',
                      'link': front.get('link')})
    # A queue that takes no work is one line, its cause: the canary failing,
    # the front holding and the certificate alarm are the same fact.
    down, folded = _down_queues(alarms), set()
    # The pilot_supply alarm and the queue's pilot supply part are one
    # judgment (pilot_supply.py): one line, linked to the alarm.
    short = {a['queue']: a for a in alarms or []
             if a.get('queue') and str(a.get('dedupe_key')).startswith('pilot_supply:')}
    for s in sites:
        live = [q for q in s['queues'] if q['status'] == 'live']
        if not live:
            continue
        for q in live:
            subject = _subject_name(s, q, live)
            if q['id'] in down:
                stall, certificate = down[q['id']]
                folded.add(stall['id'])
                if q['id'] in short:
                    folded.add(short[q['id']]['id'])
                cause = stall['title'].split(' stalled: ', 1)[-1]
                if certificate:
                    folded.add(certificate['id'])
                    cause = certificate['title'].split(': ', 1)[-1]
                items.append({'level': 'red', 'site': s['id'], 'key': f"down:{q['id']}",
                              'text': f'{subject} down: {cause}',
                              'link': f"{PUBLIC}/alarms/events/{stall['id']}/"})
                continue
            f = q.get('front') or {}
            level, words = FRONT_STATES.get(f.get('state'), ('grey', f.get('state') or ''))
            # A feed switch is the site's own state line, with who, when
            # and why, composed when the record is read (_site_state_items).
            # An empty ready buffer is no line: the header counts what is ready.
            if (f.get('state') and f.get('state') not in ('supplied', 'fed', 'no_work')
                    and f.get('reason') not in FEED_SWITCH_REASONS):
                reason = FRONT_REASONS.get(f.get('reason'), '')
                # A known gate names itself in place of "a gate is red".
                if f.get('state') == 'degraded' and reason:
                    words = 'holds new releases'
                items.append({'level': level, 'site': s['id'], 'key': f"front:{q['id']}",
                              'text': f"Front, {subject}: {words}{', ' + reason if reason else ''}",
                              'link': front.get('link')})
            for name, p in q['health']['parts'].items():
                if p['level'] not in ('amber', 'red'):
                    continue
                link = (q['links'].get('slots') if name == 'pilot_supply' else
                        q['links'].get('canary') if name == 'canary' else
                        q['links'].get('snapper'))
                if name == 'pilot_supply' and q['id'] in short:
                    folded.add(short[q['id']]['id'])
                    link = f"{PUBLIC}/alarms/events/{short[q['id']]['id']}/"
                items.append({'level': p['level'], 'site': s['id'], 'key': f"health:{q['id']}:{name}",
                              'text': f"{subject} {PART_NAMES.get(name, name)}: {p['note']}",
                              'link': link})
    seen = set()
    for a in alarms or []:  # newest first
        if a['id'] in folded:
            continue
        title = a['title']
        # one line per task: the failure-rate alarms fire per task, and
        # several alarms (and older events) can name the same one
        task = TASK_ALARM_RE.match(title)
        key = ('task', task.group(1)) if task else ('title', title)
        if key in seen:
            continue
        seen.add(key)
        # The alarm engine selects approaching pings by their lead time.
        # Their recorded title's countdown ages, and an overdue ping keeps
        # it at severity alarm; display the due date.
        ping = a.get('severity') == 'ping'
        due = DUE_RE.match(title) if not task else None
        if task:
            number, state, rate, name = task.groups()
            text = f'Final failures {rate}, task {number} ({state}): {name}'
            key = f'alarm:task:{number}'
        elif due:
            date, what = due.groups()
            text = f"{'Due' if ping else 'Overdue, due'} {date}: {what}"
            key = f'due:{date}:{what}'
        else:
            # An alarm's title says what is wrong; only a ping is labelled
            # (Torre Wenaus, 2026-10-30: "'Alarm:' is not needed in prod now").
            text = title.replace(' — ', ': ')
            if ping:
                text = f'Due: {text}'
            key = f'alarm:{title}'
        items.append({'level': 'amber' if ping else 'red', 'text': text, 'key': key,
                      'link': f"{PUBLIC}/alarms/events/{a['id']}/"})
    for st in storage:
        for name, p in st['health']['parts'].items():
            if p['level'] in ('amber', 'red'):
                items.append({'level': p['level'], 'key': f"storage:{st['id']}:{name}",
                              'text': f"{st['name']}: {p['note']}",
                              'link': (st.get('links') or {}).get('storage')})
    if assessment:
        level = {'ok': 'green', 'green': 'green', 'warn': 'amber', 'warning': 'amber',
                 'amber': 'amber', 'fail': 'red', 'error': 'red', 'red': 'red'}.get(
                     assessment['status'], 'grey')
        if level in ('amber', 'red'):
            items.append({'level': level, 'key': 'assessment',
                          'text': f"Campaign assessment: {assessment['summary']}",
                          'link': f'{PUBLIC}/ai/assessments/?subject_type=campaign_task,campaign'})
    items.sort(key=lambda i: LEVEL_ORDER.get(i['level'], 2))
    return items


def incomplete_registration_link(observed_at):
    """The same completion window and registration subset as the count."""
    if isinstance(observed_at, str):
        observed_at = datetime.fromisoformat(observed_at)
    return f'{PUBLIC}/panda/jobs/?' + urlencode({
        'status': 'finished', 'registration': 'incomplete', 'hours': 1,
        'ended_after': (observed_at - timedelta(hours=1)).isoformat(),
        'ended_before': observed_at.isoformat(),
    })


def _dashboard_campaign():
    """The newest campaign with delivered data, whichever is set current
    (Torre Wenaus, 2026-12-22), from the same cached completion product as
    Nav."""
    from monitor_app.cached_product import get_product
    from swf_epicprod.analytics.completion import completion_product_value

    product = get_product('prod_hub_campaign_completion', completion_product_value,
                          ttl_seconds=600)
    delivering = [row for row in product['value'] or []
                  if (row.get('overall') or {}).get('delivered_events')]
    if not delivering:
        return None
    row = max(delivering, key=lambda r: r['campaign'])
    totals = row['overall']
    return {'id': row['campaign'], 'delivered_since': totals.get('delivered_since'),
            'events': totals.get('delivered_events'), 'bytes': totals.get('bytes'),
            'configurations': totals.get('configurations')}


def _gke_workers(cfg, queue='BNL_ePIC_GOOGLE_es'):
    """The GKE controller's fresh worker reading for its queue, its age, and
    the pilot-supply part it gives (swf-epicprod GKE_PILOT_FLOW.md): the
    controller, not Harvester, supplies this queue."""
    from monitor_app.models import CachedProduct
    from swf_epicprod.gke_pilots import CAPABILITY_KEY

    row = CachedProduct.objects.filter(key=CAPABILITY_KEY).first()
    cap = (row.value or {}) if row else {}
    age = ((timezone.now() - row.built_at).total_seconds()
           if row and row.built_at else None)
    fresh = (age is not None and 0 <= age <= REPORT_STALE_SECONDS
             and cap.get('queue') == queue)
    workers = cap.get('workers') if fresh else None
    if workers is not None and (workers.get('error') or not all(
            isinstance(workers.get(key), int) for key in ('pending', 'running'))):
        workers = None
    latest = (workers or {}).get('latest') or {}
    state = 'red' if latest.get('failed') else 'green' if workers is not None else 'amber'
    text = (f"{workers['pending']} pilots waiting, {workers['running']} running"
            if workers is not None else 'pilot supply unknown')
    return workers, age, _part(state, None, text)


def _google_pilot_display(site, cfg):
    """Supply counts for the ordinary production presentation; diagnostics stay in the controller record."""
    queue = next((q for q in site['queues'] if q['id'] == 'BNL_ePIC_GOOGLE_es'), None)
    if not queue or not queue.get('production_display'):
        return
    limit = int(cfg.get('gke_pilots.max_pods') or 0)
    workers, age, workers_part = _gke_workers(cfg, queue['id'])
    if workers is not None:
        pending, running = workers.get('pending'), workers.get('running')
        queue['pilots'] = {'report': 'gke-pilots', 'waiting': pending,
                           'waiting_current': pending, 'waiting_source': 'gke-pilots',
                           'running': running, 'limit': limit,
                           'per_slot': 1, 'report_age_seconds': round(age, 1),
                           'report_stale_seconds': REPORT_STALE_SECONDS,
                           'limit_source': 'controller', 'error': None}
    else:
        queue['pilots'] = None
    status_level = 'green' if queue['status'] == 'live' else 'blue' if queue['status'] == 'commissioning' else 'grey'
    queue['health'] = _health({'status': _part(status_level, queue['status'], queue['status']),
                               'gke_workers': workers_part})
    queue['status_reason'] = queue['status']
    site['health'] = {'level': _worst(q['health']['level'] for q in site['queues']),
                      'parts': {q['id']: q['health']['level'] for q in site['queues']}}
    site['status_reason'] = queue['status']


def _report_header(record):
    """Display-ready header blocks shared by the dashboard and room."""
    queues = [q for site in record.get('sites', []) for q in site.get('queues', [])]

    def total(key):
        return (sum(q[key] for q in queues)
                if queues and all(q.get(key) is not None for q in queues) else None)

    def number(value, divisor=1, suffix=''):
        if value is None:
            return '—'
        scaled = value / divisor
        # A scaled value below ten keeps one decimal: 0.6M, not 1M.
        if divisor != 1 and 0 < scaled < 9.95:
            return f'{scaled:.1f}{suffix}'
        return f'{int(scaled + 0.5):,}{suffix}'

    def metric(value, label, colour, link, detail):
        return {'value': value, 'label': label, 'colour': colour, 'link': link, 'detail': detail}

    jobs = f'{PUBLIC}/panda/jobs/'
    front = f'{PUBLIC}/panda/front/#ready'
    campaign = record.get('campaign') or {}
    plan = f"{PUBLIC}/pcs/plan/?campaign={quote(campaign.get('id') or '')}"
    thread_count = total('processing_threads')
    thread_value = number(thread_count)
    thread_detail = 'Cores carrying payload work in running production jobs'
    known_threads = total('processing_known_threads')
    if thread_count is None and known_threads:
        thread_value = number(known_threads)
        thread_detail += '; lower bound because some jobs have no fresh payload-thread measurement'
    since = campaign.get('delivered_since')
    if since:
        date = datetime.fromisoformat(str(since))
        since = f"{date.strftime('%b')} {date.day}"
    return [
        {'id': 'computing', 'title': 'Computing now', 'link': f'{PUBLIC}/panda/compute-efficiency/',
         'detail': 'Compute efficiency history by site and month or week.',
         'metrics': [metric(thread_value, 'cores', '#edf2f1',
                            jobs + '?status=running&days=2', thread_detail),
                     metric(number(total('finished_cores_1h')), 'finish/1h', '#7fce95',
                            jobs + '?status=finished&days=1', 'Core completions in the last hour')]},
        {'id': 'work', 'title': 'Work available', 'link': front,
         'detail': 'Queued jobs and input work not yet generated into jobs.',
         'metrics': [metric(number(total('queued')), 'queued', '#a79b8f',
                            jobs + '?status=queued&days=30', 'Jobs waiting to start'),
                     metric(number(total('ungenerated')), 'to generate', '#9cabb5',
                            front, 'Input work not yet generated into jobs')]},
        {'id': 'campaign', 'title': 'Campaign ' + (campaign.get('id') or '—'),
         'subtitle': 'delivered since ' + (since or '—'), 'link': plan,
         'detail': 'Campaign delivery recorded in the production plan.',
         'metrics': [metric(number(campaign.get('events'), 1e6, 'M'), 'events', '#7fce95',
                            plan, 'Delivered events'),
                     metric(number(campaign.get('bytes'), 1e12), 'TB', '#7fce95',
                            plan, 'Delivered data in decimal terabytes')],
         'footer': {'text': number(campaign.get('configurations')) + ' physics configs',
                    'link': plan, 'detail': 'Physics configurations in this campaign'}},
    ]


def get_snapshot(refresh=False):
    """The stored record, rebuilt behind the request when older than the
    TTL (docs/CACHED_PRODUCTS.md)."""
    from monitor_app.cached_product import get_product
    from monitor_app.models import SysConfig
    from swf_epicprod.regulation import PILOTS_PER_WORKER
    result = get_product(PRODUCT_KEY, build, TTL_SECONDS, refresh=refresh)
    value = dict(result.get('value') or {})
    # Correct the old queue-wide labels immediately, without rebuilding
    # the cached census, storage or histories.
    if value.get('live') and value['live'].get('numbering') != 'site':
        value['live'] = _live_records()
    # Labels follow the current shared vocabulary even while counts are cached.
    value['sites'] = [dict(site, execute_sites=[
        dict(item, short=short_name(item.get('name')))
        for item in site.get('execute_sites', [])
    ]) for site in value.get('sites', [])]
    status_by_queue = {q['id']: q for s in _sites_config() for q in s.get('queues', [])}
    cfg = SysConfig.get_config()
    for site in value['sites']:
        site['name'] = short_name(site.get('name') or site['id'])
        site['queues'] = [dict(q, pilots=_pilot_display(q.get('pilots')))
                          for q in site.get('queues', [])]
        for queue in site['queues']:
            declared = status_by_queue.get(queue['id']) or {}
            if declared.get('status'):
                queue['status'] = declared['status']
            queue['production_display'] = _production_display(queue['id'], queue['status'], cfg)
            queue['status_reason'] = short_text(queue.get('status_reason'))
            queue['health'] = dict(queue['health'], parts={
                key: dict(part, note=short_text(part.get('note')))
                for key, part in queue['health']['parts'].items()})
        primary = _primary_queue(site['queues'])
        site['status'] = primary['status'] if primary else 'off'
        site['status_label'] = {
            'live': '', 'commissioning': 'COMMISSIONING', 'off': 'OFF',
            'not_built': 'OFF', 'not_live': 'OFF',
        }.get(site['status'], site['status'].replace('_', ' ').upper())
        if site['status'] != 'live':
            site['status_label'] = INACTIVE_SITE_LABELS.get(site['id'], site['status_label'])
        else:
            site['status_label'] = LIVE_SITE_LABELS.get(site['id'], '')
        site['status_level'] = (
            'grey' if site['id'] in INACTIVE_SITE_LABELS and site['status'] != 'live' else
            'blue' if site['status'] == 'commissioning' else
            None if site['status'] == 'live' else 'grey')
        site['production_panel'] = True
        site['status_reason'] = (primary or {}).get('status_reason') or site['status_label']
        # A live site whose front feed an operator switched off, with the
        # reason recorded, says so in its panel: running work continues,
        # the front sends no more.
        off = [q['id'] for q in site['queues']
               if cfg.get(f"front.queue.{q['id']}.feed") is False
               and cfg.get(f"front.queue.{q['id']}.feed_off_reason")]
        if site['status'] == 'live' and off:
            site['status_label'] = 'Pressure front OFF'
            site['status_level'] = 'red'
            site['status_reason'] = (f"{', '.join(off)}: the pressure front's feed is off; running work "
                                     f"continues. {cfg.get(f'front.queue.{off[0]}.feed_off_reason')}")
        if primary:
            site['links'] = dict(primary['links'])
        limits = []
        for queue in site['queues']:
            control = _worker_limit(cfg, queue['id'])
            if control:
                width = control.get('cores_per_worker') or PILOTS_PER_WORKER.get(queue['id'])
                core_limit = control['limit'] * width if isinstance(width, int) and width > 0 else None
                limits.append(dict(control, queue=queue['id'], core_limit=core_limit))
        site['worker_limit'] = None
        if limits:
            levels = ', '.join(f"{item['core_limit']:,}" if item['core_limit'] is not None
                               else 'unavailable' for item in limits)
            detail = '\n'.join(
                f"{item['queue']}: {item['core_limit'] if item['core_limit'] is not None else 'unknown'} "
                f"core ceiling ({item['limit']:,} Harvester allocations); "
                f"{item.get('reason') or 'operator override'}. "
                'Existing allocations finish normally.' for item in limits)
            site['worker_limit'] = {
                'active': True, 'controls': limits,
                'notice': {'text': f'Core limit {levels}', 'level': 'red',
                           'detail': detail,
                           'link': (site.get('links') or {}).get('panda_queue')},
            }
        if site['id'] == 'google':
            site.pop('board', None)
            _google_pilot_display(site, cfg)
        if isinstance(site.get('fair_share'), dict):
            share = site['fair_share']
            site['fair_share'] = dict(share, notice=_fair_share_notice(
                share, (site.get('links') or {}).get('panda_queue')))
    from monitor_app.processing_activity import product as processing_product
    try:
        activity = processing_product()
        measured = activity.get('value') or {}
        # The last measured counts stand until the measurement refreshes; a
        # count is never blanked (processing_activity holds a queue's last
        # complete count while any of its jobs is unmeasured).
        # An Event Service queue's production shows as events, not finished
        # jobs: its jobs finish once in hours (PROD_DASHBOARD.md).
        from swf_epicprod.es_closeout import setting as es_setting
        es_queues = set(es_setting('queues', seed=False) or ())
        for site in value['sites']:
            for queue in site['queues']:
                row = (measured.get('queues') or {}).get(queue['id'], {})
                queue['processing_threads'] = row.get('threads', 0)
                queue['processing_known_threads'] = row.get('known_threads', 0)
                queue['processing_unknown_jobs'] = row.get('unknown_jobs', 0)
                queue['processing_threads_at'] = row.get('threads_at')
                queue['event_service'] = queue['id'] in es_queues
                queue['events_1h'] = row.get('events_1h', 0)
                queue['events_unknown_jobs'] = row.get('events_unknown_jobs', 0)
            counts = [q['processing_threads'] for q in site['queues']]
            site['processing_threads'] = sum(counts) if all(n is not None for n in counts) else None
            for executor in site.get('execute_sites', []):
                matches = [r for name, r in (measured.get('executors') or {}).items()
                           if (_uncut_site(name) or 'not reported') == executor['name']]
                counts = [r.get('threads') for r in matches]
                executor['processing_threads'] = (sum(counts) if all(n is not None for n in counts)
                                                  else sum(r['known_threads'] for r in matches))
        value['processing_observed_at'] = measured.get('observed_at')
    except Exception:
        logger.exception('Payload processing activity unavailable')
        for site in value['sites']:
            site['processing_threads'] = None
            for queue in site['queues']:
                queue['processing_threads'] = None
    trends = value.get('trends')
    if trends:
        trends = dict(trends, sites=[dict(s, name=short_name(s.get('name')))
                                    for s in trends.get('sites', [])])
        value['trends'] = trends
        known = {s['id'] for s in trends.get('sites', [])}
        missing = [s for s in value['sites'] if s['id'] not in known]
        if missing:
            empty = [None] * len(trends.get('t') or [])
            value['trends'] = dict(trends, sites=[*trends.get('sites', []), *(
                {'id': s['id'], 'name': s['name'], 'detail': 'No trend samples yet',
                 **{key: list(empty) for key in ('running', 'queued', 'finished', 'failed')}}
                for s in missing)])
    if value.get('observed_at'):
        value['storage'] = [dict(row, links=dict(row.get('links') or {},
            failed=incomplete_registration_link(value['observed_at'])))
            if row.get('id') == 'jlab-rucio' else row
            for row in value.get('storage', [])]
    from monitor_app.site_core_metrics import product as core_product, ready_capacity
    try:
        core_result = core_product()
        core_data = core_result.get('value') or {}
        # The last complete accounting stands until the next one replaces it
        # (PROD_DASHBOARD.md, never blank): the product rebuilds behind a
        # read, so the first read after the dashboard sat unattended finds it
        # old, and blanking then dropped every curve but running.
        core_fresh = bool(core_data.get('since'))
        google = core_data.get('google') or {}
        for site in value['sites']:
            for queue in site['queues']:
                row = (core_data.get('queues') or {}).get(queue['id'], {})
                for key in ('finished_cores_1h', 'failed_cores_1h', 'queued_cores',
                            'finished_jobs_1h', 'failed_jobs_1h'):
                    queue[key] = row.get(key, 0) if core_fresh else None
                queue['queued_jobs'] = row.get('queued_jobs', 0) if core_fresh else None
                if queue['id'] == google.get('queue'):
                    site['node_cap'] = google['nodes']
                    site['cores_per_node'] = google['cores_per_node']
                    queue['queued_core_demand'] = row.get('queued_core_demand', 0)
                if queue['id'] == perlmutter_production.QUEUE:
                    # The nodes running now, from PanDA's worker table, so the
                    # title corrects itself (Torre Wenaus, 2026-10-28: "title
                    # should be auto correct"), and each node's work lanes
                    # With no worker reading (an older record, a failed
                    # read), the running jobs, one per node: never a false 0.
                    workers_now = queue.get('workers_now')
                    site['node_cap'] = (int(workers_now.get('running') or 0) if workers_now
                                        else int(queue.get('running') or 0))
                    site['cores_per_node'] = int(perlmutter_production.SHAPE['slots'])
            trend = next((t for t in (value.get('trends') or {}).get('sites', [])
                          if t['id'] == site['id']), None)
            if not trend:
                continue
            ids = [q['id'] for q in site['queues']]
            times = value['trends']['t']
            for state in ('finished', 'failed'):
                trend[f'{state}_cores'] = [
                    sum((core_data.get('ended', {}).get(stamp, {}).get(q, {}).get(state, 0)) for q in ids)
                    if core_fresh and stamp >= core_data['since'] else None for stamp in times]
            if not core_fresh:
                trend['queued_cores'] = [None] * len(times)
            elif site['id'] == 'google' and google:
                trend['queued_cores'] = [ready_capacity(n, google['nodes'], google['cores_per_node'])
                                         if n is not None else None for n in trend['queued']]
            elif perlmutter_production.QUEUE in ids:
                # A waiting whole-node job counts its node's 128 work lanes,
                # as the panel's figure does (site_core_metrics); the non-ES
                # queue takes no production.
                lanes = int(perlmutter_production.SHAPE['slots'])
                trend['queued_cores'] = [n * lanes if n is not None else None
                                         for n in trend['queued']]
            else:
                # The native OSG/GREX queues use one core per queued job.
                trend['queued_cores'] = list(trend['queued'])
            # The plot's live right end: the panel's own figures now, so the
            # number and the curve's end agree (PROD_DASHBOARD.md).
            trend['live'] = {'cores': site.get('processing_threads'),
                             'queued_cores': (sum(q.get('queued_cores') or 0 for q in site['queues'])
                                              if core_fresh else None)}
        if value.get('trends'):
            value['trends']['live_t'] = value.get('processing_observed_at') or value.get('observed_at')
    except Exception:
        logger.exception('Site core accounting unavailable')
    try:
        value['campaign'] = _dashboard_campaign()
    except Exception:
        logger.exception('Dashboard campaign summary unavailable')
        value['campaign'] = None
    value['report'] = dict(value.get('report') or {}, header=_report_header(value),
                          text=_report_text(value.get('pressure_front') or {}, value['sites'],
                                            value.get('storage') or []))
    # Each state a site is in is a line, every line is numbered, and each
    # site carries its lines and its bullet (COMP_SNAPSHOT.md, Report).
    try:
        state_items = _site_state_items(value, cfg)
    except Exception:
        logger.exception('Site state lines unavailable')
        state_items = [{'level': 'red', 'key': 'error:state',
                        'text': 'Site state lines unavailable: see the monitor log'}]
    _site_paused(value)
    value['report']['items'] = _numbered(
        [dict(item, text=short_text(item.get('text')))
         for item in value['report'].get('items', []) + state_items], value['sites'])
    value['age_seconds'] = result.get('age_seconds')
    value['refreshing'] = result.get('refreshing')
    return value
