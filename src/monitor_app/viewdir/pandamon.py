"""
PanDA Production Monitor views.

Web views for ePIC PanDA production monitoring — jobs, tasks, errors,
activity overview, and detail pages with rich cross-linking.
"""

from django.contrib.auth.decorators import login_required
from collections import Counter

from django.shortcuts import render, redirect
from django.http import JsonResponse, HttpResponse
from django.urls import reverse
from django.conf import settings
from django.utils import timezone

import json
import logging
import os
import hashlib
import re
from html import escape
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from urllib.parse import quote, urlencode, urlparse
from zoneinfo import ZoneInfo

from ..panda.operations import BULK_OPERATION_STATUSES

from ..utils import DataTablesProcessor
from ..panda import (
    get_activity, study_job, list_jobs, task_payload_rollup,
    list_jobs_dt, job_request_size, build_tasks_window,
    job_filter_counts, task_filter_counts,
    get_task, error_summary, diagnose_jobs, job_completion_details,
    list_queues, get_queue, queue_last_use, landing_declines, node_declines,
    queue_observed,
    resource_usage, job_outcomes,
)
from ..panda.constants import (
    LIST_FIELDS, TASK_LIST_FIELDS,
    TASK_STATE_COLORS, JOB_STATE_COLORS,
)
from ..cell_fmt import fill_cell
from ..pools import readings_by_queue
from ..workers import worker_reading, allocation_product
from ..es_reading import es_reading
from ..activemq_connection import ActiveMQConnectionManager
from ..epicprod_inventory import (
    cached_payload_log_parts,
    diagnosis_for_study_data,
    inventory_for_job_context,
)
from ..epicprod_logging import log_epicprod_action

logger = logging.getLogger(__name__)


def _pcs_task_for_jeditaskid(jeditaskid):
    try:
        from pcs.models import PandaTasks, ProdTask
        row = (PandaTasks.objects
               .select_related('prod_task', 'prod_task__dataset')
               .filter(jedi_task_id=int(jeditaskid)).first())
        if row:
            return row.prod_task
        return (ProdTask.objects.select_related('dataset')
                .filter(panda_task_id=int(jeditaskid)).first())
    except Exception:
        logger.exception("PCS lookup failed for PanDA task %s", jeditaskid)
        return None


def _panda_tasks_row_for_jeditaskid(jeditaskid):
    try:
        from pcs.models import PandaTasks
        return (PandaTasks.objects
                .select_related('prod_task')
                .filter(jedi_task_id=int(jeditaskid)).first())
    except Exception:
        logger.exception("PandaTasks lookup failed for PanDA task %s", jeditaskid)
        return None


def _pcs_task_for_panda_task(task):
    pcs_task = _pcs_task_for_jeditaskid(task.get('jeditaskid'))
    if pcs_task:
        return pcs_task
    try:
        from pcs.services import reconcile_panda_task_association
        pcs_task, _row, reason = reconcile_panda_task_association(task)
        if pcs_task:
            logger.info(
                "PCS dynamic PanDA association: jediTaskID=%s task=%s reason=%s",
                task.get('jeditaskid'), pcs_task.composed_name, reason)
        return pcs_task
    except Exception:
        logger.exception("PCS dynamic association failed for PanDA task %s",
                         task.get('jeditaskid'))
        return None


def _unit_value(value, unit, *, default_unit=''):
    if value in (None, ''):
        return None
    unit = unit or default_unit
    return f'{value} {unit}'.strip()


# ── Column definitions ───────────────────────────────────────────────────────

JOB_COLUMNS = [
    {'name': 'pandaid', 'title': 'PanDA ID', 'orderable': True},
    {'name': 'jeditaskid', 'title': 'Task ID', 'orderable': True},
    {'name': 'produsername', 'title': 'User', 'orderable': True},
    {'name': 'jobstatus', 'title': 'Status', 'orderable': True},
    {'name': 'computingsite', 'title': 'Queue', 'orderable': True},
    {'name': 'transformation', 'title': 'Transformation', 'orderable': True},
    {'name': 'creationtime', 'title': 'Created', 'orderable': True},
    {'name': 'endtime', 'title': 'Ended', 'orderable': True},
    {'name': 'exec_time', 'title': 'Exec time', 'orderable': False},
    {'name': 'corecount', 'title': 'Cores', 'orderable': True},
]

JOB_FIELD_NAMES = [c['name'] for c in JOB_COLUMNS]

# Map DataTables column index to SQL ORDER BY expression
JOB_ORDER_MAP = {
    0: '"pandaid"', 1: '"jeditaskid"', 2: '"produsername"',
    3: '"jobstatus"',
    4: ('CASE WHEN "computingsite" IN (\'BNL_OSG_PanDA_1\', \'BNL_OSG_EPIC_PROD_1\') '
        'THEN COALESCE("destinationsite", \'\') '
        'ELSE "computingsite" END'),
    5: '"transformation"',
    6: '"creationtime"', 7: '"endtime"', 9: '"corecount"',
}

TASK_COLUMNS = [
    {'name': 'select', 'title': '', 'orderable': False},
    {'name': 'jeditaskid', 'title': 'Task ID', 'orderable': True},
    {'name': 'taskname', 'title': 'Task Name', 'orderable': True},
    {'name': 'status', 'title': 'Status', 'orderable': True},
    {'name': 'processingtype', 'title': 'Processing type', 'orderable': True},
    # The task's pinned queue (jedi_tasks.site); unpinned when not set.
    {'name': 'site', 'title': 'Queue', 'orderable': True},
    {'name': 'username', 'title': 'User', 'orderable': True},
    {'name': 'creationdate', 'title': 'Created', 'orderable': True},
    {'name': 'modificationtime', 'title': 'Modified', 'orderable': True},
    # Progress column shows the computed (job-based) progress since native JEDI
    # progress is always NULL in this deployment. Same rationale as Fail Rate.
    {'name': 'computed_progress', 'title': 'Progress', 'orderable': True},
    # Per-task job-count aggregates + derived failure rate are SELECT aliases
    # on build_task_query_dt's enriched query, so they're SQL-sortable.
    {'name': 'nactive', 'title': 'Active', 'orderable': True},
    {'name': 'nfinished', 'title': 'Finished', 'orderable': True},
    {'name': 'nfailed', 'title': 'Failed', 'orderable': True},
    # Running is a subset of Active (jobstatus='running').
    {'name': 'nrunning', 'title': 'Running', 'orderable': True},
    # Retries: count of job records with attemptnr > 1. Every retry creates a
    # new job record in the ePIC PanDA schema. The retry ceiling is the
    # file-level maxattempt in JEDI, set per task at submission.
    {'name': 'nretries', 'title': 'Retries', 'orderable': True},
    # Average retries per successful job — SUM(attemptnr-1) over finished
    # records / nfinished. 0 = every job passed first attempt. Efficiency
    # of the successes; complements Final Fail Rate (the permanent
    # failures). Requested by Rahman 2026-07-25.
    {'name': 'avg_retries_success', 'title': 'Avg Retries', 'orderable': True},
    # Derived from nfailed / (nfailed+nfinished). The native JEDI failurerate
    # column is always NULL in this deployment (post-processing that populates
    # it isn't running for ePIC task types), so this is the only signal shown.
    {'name': 'computed_failurerate', 'title': 'Fail Rate', 'orderable': True},
    # Final-failed: input files that exhausted the retry budget, from JEDI's
    # file-level accounting (jedi_datasets.nfilesfailed, master input rows).
    # The rate derived from these is what alarms trigger on — distinguishes
    # true failures from transient-fail-then-retry-succeeds. Job records
    # cannot express this: JEDI sets each record's maxattempt equal to its
    # own attemptnr.
    {'name': 'nfinalfailed', 'title': 'Final Failed Files', 'orderable': True},
    {'name': 'computed_finalfailurerate', 'title': 'Final Fail Rate', 'orderable': True},
]

TASK_FIELD_NAMES = [c['name'] for c in TASK_COLUMNS]

# The tasks list is served from a cached full-window product
# (docs/CACHED_PRODUCTS.md): one batch aggregation over the whole days
# window, built by queries.build_tasks_window, cached in swfdb and
# reused across users and draws. Sorting, filtering, and paging happen
# in-process over the product rows, so aggregate-column sorts cost
# nothing at the PanDA DB (the retired per-draw LATERAL cost ~2 s per
# aggregate sort). Each product row carries the rendered cells plus a
# raw record keyed by TASK_FIELD_NAMES for sort/filter/search.
TASKS_WINDOW_TTL_SECONDS = 120
TASKS_WINDOW_CAP = 5000
# Search parity with the retired SQL path (TASK_SEARCH_FIELDS).
TASKS_WINDOW_SEARCH_FIELDS = ('jeditaskid', 'taskname', 'status', 'username',
                              'processingtype', 'workinggroup', 'transpath')

ERROR_COLUMNS = [
    {'name': 'error_source', 'title': 'Component', 'orderable': False},
    {'name': 'error_code', 'title': 'Code', 'orderable': False},
    {'name': 'error_diag', 'title': 'Diagnostic', 'orderable': False},
    {'name': 'count', 'title': 'Count', 'orderable': False},
    {'name': 'task_count', 'title': 'Tasks', 'orderable': False},
    {'name': 'avg_time_to_error', 'title': 'Avg time to error',
     'orderable': False},
    {'name': 'users', 'title': 'Users', 'orderable': False},
    {'name': 'sites', 'title': 'Sites', 'orderable': False},
]


def _duration_text(seconds):
    """Compact human duration: 42s, 12.5m, 3.4h, 2.1d."""
    if seconds is None:
        return ''
    seconds = float(seconds)
    if seconds < 120:
        return f'{seconds:.0f}s'
    if seconds < 7200:
        return f'{seconds / 60:.1f}m'
    if seconds < 172800:
        return f'{seconds / 3600:.1f}h'
    return f'{seconds / 86400:.1f}d'

DIAG_COLUMNS = [
    {'name': 'pandaid', 'title': 'PanDA ID', 'orderable': False},
    {'name': 'jeditaskid', 'title': 'Task ID', 'orderable': False},
    {'name': 'produsername', 'title': 'User', 'orderable': False},
    {'name': 'jobstatus', 'title': 'Status', 'orderable': False},
    {'name': 'computingsite', 'title': 'Site', 'orderable': False},
    {'name': 'errors', 'title': 'Errors', 'orderable': False},
    {'name': 'endtime', 'title': 'Ended', 'orderable': False},
]


# ── Helpers ──────────────────────────────────────────────────────────────────

_EASTERN = ZoneInfo('America/New_York')


def _panda_view_text_url(url):
    return reverse('monitor_app:panda_view_text') + '?' + urlencode({'url': url})


def _linkify(text):
    """Wrap text in an <a> tag if it looks like a URL.

    TRF links (pandaserver-doma.cern.ch/trf/) are routed through our
    view-text endpoint which extracts readable content from self-extracting zips.
    """
    if text and text.startswith(('http://', 'https://')):
        href = text
        if 'pandaserver-doma.cern.ch/trf/' in text:
            href = _panda_view_text_url(text)
        return f'<a href="{href}" target="_blank" rel="noopener">{text}</a>'
    return text


_NAIVE_ISO_RE = re.compile(r'^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.\d+)?$')


def _tag_panda_utc(obj):
    """PanDA DB timestamps are naive UTC. Stamp the offset onto naive ISO
    strings, in place, so downstream formatters render true Eastern."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(value, str):
                if _NAIVE_ISO_RE.match(value):
                    obj[key] = value + '+00:00'
            elif isinstance(value, (dict, list)):
                _tag_panda_utc(value)
    elif isinstance(obj, list):
        for item in obj:
            _tag_panda_utc(item)


def _fmt_dt(val):
    """Format an ISO datetime string or datetime object for display.
    Naive values are PanDA DB timestamps, which are UTC."""
    if not val:
        return ''
    if isinstance(val, str):
        try:
            val = datetime.fromisoformat(val)
        except (ValueError, TypeError):
            return val
    if val.tzinfo is None:
        val = val.replace(tzinfo=dt_timezone.utc)
    return val.astimezone(_EASTERN).strftime('%Y%m%d %H:%M:%S')


def _exec_duration(job):
    """Return execution seconds for a terminal job from raw SQL timestamps."""
    if job.get('jobstatus') not in {'finished', 'failed'}:
        return None
    start = job.get('starttime')
    end = job.get('endtime')
    try:
        if isinstance(start, str):
            start = datetime.fromisoformat(start)
        if isinstance(end, str):
            end = datetime.fromisoformat(end)
        seconds = (end - start).total_seconds()
    except (TypeError, ValueError):
        return None
    return seconds if seconds >= 0 else None


_fill_cell = fill_cell  # backwards-compat alias within this module


DAYS_OPTIONS = [
    (1, '1d'),
    (3, '3d'),
    (7, '7d'),
    (14, '14d'),
    (30, '30d'),
    (90, '3mo'),
    (180, '6mo'),
    (365, '1yr'),
]


def _url_with_query(view_name, **params):
    return reverse(view_name) + '?' + urlencode(params)


def _get_days(request):
    """Extract days parameter from request, default 7."""
    try:
        return int(request.GET.get('days', 7))
    except (ValueError, TypeError):
        return 7


def _get_jobs_days(request):
    """The jobs page's window in days: whole days from the selector, or
    the fraction of a day the page narrowed a too-large request to
    (``_judge_jobs_request``), which its table and count calls carry
    back. Default 7. ``hours`` sets it in hours when ``days`` is not
    given: the computing-centre floor's displays cover 12 hours and its
    links say hours=12 (Torre Wenaus, 2026-10-22)."""
    taskid = request.GET.get('taskid', '').strip()
    if taskid.isdigit() and (request.GET.get('days') == 'all' or
                            not any(key in request.GET for key in ('days', 'hours'))):
        from ..panda.queries import task_history_days
        return task_history_days(taskid)
    if 'days' not in request.GET and request.GET.get('hours'):
        try:
            hours = float(request.GET['hours'])
        except (ValueError, TypeError):
            hours = 0
        if hours > 0:
            days = hours / 24
            return int(days) if days == int(days) else days
    raw = request.GET.get('days', 7)
    try:
        days = float(raw)
    except (ValueError, TypeError):
        return 7
    if days <= 0:
        return 7
    return int(days) if days == int(days) else days


# The most jobs the jobs page builds for at once. Its queries are
# aggregates and one paged read, a second or two at 400k jobs; the cap
# keeps a 30-day, all-site ask from holding a web worker and the PanDA
# database for a minute. A larger ask is narrowed to its newest slice
# and the page says so (the yellow panel), as the PanDA monitor does.
JOBS_PAGE_CAP = 100000


def _window_label(days):
    """'last 7 days', 'last 21 h', 'last 40 min'."""
    if days >= 1 and days == int(days):
        return f'last {int(days)} day' + ('' if days == 1 else 's')
    hours = days * 24
    if hours >= 2:
        return f'last {hours:.0f} h'
    return f'last {hours * 60:.0f} min'


def _judge_jobs_request(days, status, username, site, taskid,
                        ended_after, ended_before, execsite=None,
                        registration=None):
    """Examine what a jobs-list request asks for before building it.

    Counts the jobs the request covers; over JOBS_PAGE_CAP the window
    is halved, anchored at its end, until the count fits (at most eight
    halvings: a week becomes 40 minutes). Returns the window to build
    for, (days, ended_after, ended_before), and a notice for the page
    when it was narrowed, or None. A count that fails leaves the
    request as asked."""
    # A task is an indexed, server-side selection with paged rows. Never
    # silently replace its requested history with an all-site size limit.
    if taskid:
        return days, ended_after, ended_before, None
    asked = job_request_size(
        days=days, status=status, username=username, site=site,
        taskid=taskid, ended_after=ended_after, ended_before=ended_before,
        execsite=execsite, registration=registration)
    if asked is None or asked <= JOBS_PAGE_CAP:
        return days, ended_after, ended_before, None
    asked_label = (
        f"{ended_after.astimezone(ZoneInfo(settings.TIME_ZONE)):%m-%d %H:%M}"
        f" to {ended_before.astimezone(ZoneInfo(settings.TIME_ZONE)):%m-%d %H:%M} ET"
        if ended_after is not None else _window_label(days))
    count = asked
    for _ in range(8):
        if ended_after is not None:
            ended_after = ended_before - (ended_before - ended_after) / 2
        else:
            days = days / 2
        count = job_request_size(
            days=days, status=status, username=username, site=site,
            taskid=taskid, ended_after=ended_after, ended_before=ended_before,
            execsite=execsite, registration=registration)
        if count is None or count <= JOBS_PAGE_CAP:
            break
    shown_label = (
        f"the {(ended_before - ended_after).total_seconds() / 3600:.1f} h"
        f" ending {ended_before.astimezone(ZoneInfo(settings.TIME_ZONE)):%m-%d %H:%M} ET"
        if ended_after is not None else f'the {_window_label(days)}')
    notice = (
        f'This request covers {asked:,} jobs ({asked_label}), more than '
        f'this page builds for at once ({JOBS_PAGE_CAP:,}). Showing '
        f'{shown_label}'
        + (f' ({count:,} jobs)' if count is not None else '')
        + '. Add a status, user, site or task filter, or pick a shorter '
        'window, for the selection you want.')
    return days, ended_after, ended_before, notice


def _get_ended_window(request):
    """Exact terminal-job interval carried by Snapper drill-down links."""
    from django.utils.dateparse import parse_datetime

    after = parse_datetime((request.GET.get('ended_after') or '').strip())
    before = parse_datetime((request.GET.get('ended_before') or '').strip())
    if (after is None or before is None
            or after.tzinfo is None or before.tzinfo is None
            or after >= before):
        return None, None
    return after, before


def _days_context(days, options=DAYS_OPTIONS):
    """Build days selector context for templates."""
    return {
        'days': days,
        'days_options': [
            {'value': value, 'label': label, 'active': value == days}
            for value, label in options
        ],
    }


# The jobs page also offers the floor's 12 hours.
JOBS_DAYS_OPTIONS = [(0.5, '12h')] + DAYS_OPTIONS


# ── Activity overview ────────────────────────────────────────────────────────

def _activity_product(days, refresh):
    """PanDA activity aggregates as a cached product
    (docs/CACHED_PRODUCTS.md): served from the store, rebuilt behind.
    A builder error raises so a transient failure is never cached."""
    from ..cached_product import get_product

    def build():
        data = get_activity(days=days)
        if 'error' in data:
            raise RuntimeError(data['error'])
        return data

    return get_product(f'panda_activity:v2:{days}', build,
                       ttl_seconds=300, refresh=refresh)


def _snapper_embed_product(days, refresh):
    """Curves-only Snapper state-history plot over the page's window
    (snapper_ai.embed), served as a cached product. Windows beyond the
    embed's 30-day clamp share one key: their content is identical."""
    from django.utils import timezone as dj_timezone

    from snapper_ai.embed import MAX_EMBED_DAYS, embed_context
    from ..cached_product import get_product

    def build():
        now = dj_timezone.now()
        ctx = embed_context('epicprod', now - timedelta(days=days), now,
                            families=('In-flight jobs', 'Tasks'))
        if ctx.get('error'):
            raise RuntimeError(ctx['error'])
        return ctx

    key_days = min(days, MAX_EMBED_DAYS + 1)
    return get_product(f'snapper_embed:v3:epicprod:{key_days}', build,
                       ttl_seconds=300, refresh=refresh)


def panda_activity(request):
    days = max(1, min(_get_days(request), 365))
    if request.GET.get('chip') == '1':
        # Read-only freshness status for the chip's bounded poll while
        # "refreshing…" shows. Reads the store rows directly — never
        # triggers a build.
        from snapper_ai.embed import MAX_EMBED_DAYS

        from ..models import CachedProduct
        keys = [f'panda_activity:{days}',
                f'snapper_embed:v3:epicprod:'
                f'{min(days, MAX_EMBED_DAYS + 1)}']
        rows = list(CachedProduct.objects.filter(key__in=keys))
        built = [row.built_at for row in rows if row.built_at]
        return JsonResponse({
            'built_at': (min(built).isoformat()
                         if len(built) == len(keys) else None),
            'refreshing': any(row.building_since for row in rows),
        })
    refresh = request.GET.get('refresh') == '1'
    built_ats = []
    refreshing = False
    try:
        product = _activity_product(days, refresh)
        data = product['value'] or {
            'error': 'PanDA activity is building — reload shortly.'}
        if product['built_at']:
            built_ats.append(product['built_at'])
        refreshing = refreshing or product['refreshing']
    except Exception as e:
        logger.error('panda activity build failed: %s', e)
        data = {'error': str(e)}
    if 'error' in data:
        data = {'error': data['error']}
    data.update(_days_context(days))
    try:
        embed_product = _snapper_embed_product(days, refresh)
        data['snapper_embed'] = embed_product['value'] or {
            'scope': 'epicprod',
            'error': 'state history is building — reload shortly.'}
        if embed_product['built_at']:
            built_ats.append(embed_product['built_at'])
        refreshing = refreshing or embed_product['refreshing']
    except Exception as e:
        logger.error('snapper embed failed for panda activity: %s', e)
        data['snapper_embed'] = {'scope': 'epicprod', 'error': str(e)}
    if built_ats:
        data['product_built_at_text'] = (
            min(built_ats).astimezone(ZoneInfo(settings.TIME_ZONE))
            .strftime('%Y-%m-%d %H:%M ET'))
        data['product_built_at_iso'] = min(built_ats).isoformat()
        data['product_refreshing'] = refreshing
    return render(request, 'monitor_app/panda_activity.html', data)


def _compute_usage_dates(request):
    """Parse an inclusive Eastern calendar-date range from the request."""
    today = datetime.now(ZoneInfo(settings.TIME_ZONE)).date()
    try:
        start_date = date.fromisoformat(
            request.GET.get('start') or str(today - timedelta(days=29)))
        end_date = date.fromisoformat(request.GET.get('end') or str(today))
    except ValueError:
        return None, 'start and end must be dates in YYYY-MM-DD form'
    if start_date > end_date:
        return None, 'start must be on or before end'
    bucket = (request.GET.get('bucket') or 'day').strip().lower()
    if bucket not in {'day', 'week'}:
        return None, "bucket must be 'day' or 'week'"
    return (start_date, end_date, bucket), ''


COMPUTE_USAGE_WORK = {'epicproduction': 'ePIC production'}


def _compute_usage_work(request):
    """The page's work selection: a processing type from
    COMPUTE_USAGE_WORK (``processingtype=epicproduction``), or all work
    at the queues when absent or unknown."""
    value = (request.GET.get('processingtype') or '').strip()
    return value if value in COMPUTE_USAGE_WORK else ''


def _query_compute_usage(start_date, end_date, bucket, site=None,
                         series_rollup=False, processingtype=''):
    """Plot-ready resource data for an inclusive Eastern date range,
    served as a cached product (docs/CACHED_PRODUCTS.md): the PanDA-DB
    aggregation never builds in the request path once a key is
    filled."""
    from ..cached_product import get_product

    def build():
        tz = ZoneInfo(settings.TIME_ZONE)
        start_time = datetime.combine(start_date, time.min, tzinfo=tz)
        end_time = datetime.combine(
            end_date + timedelta(days=1), time.min, tzinfo=tz)
        usage = resource_usage(
            start_time=start_time,
            end_time=end_time,
            bucket=bucket,
            site=site,
            series_rollup=series_rollup,
            execute_sites=True,
            processingtype=processingtype or None,
        )
        if usage.get('error'):
            raise RuntimeError(usage['error'])
        usage['display_window'] = {
            'start': start_date.isoformat(),
            'end': end_date.isoformat(),
            'timezone': settings.TIME_ZONE,
        }
        return usage

    key = (f'compute_usage:v6:{start_date}:{end_date}:{bucket}'
           f":{site or ''}:{int(series_rollup)}"
           + (f':{processingtype}' if processingtype else ''))
    try:
        product = get_product(key, build, ttl_seconds=300)
    except Exception as e:                                  # noqa: BLE001
        logger.error('compute usage build failed: %s', e)
        return None, str(e)
    usage = product['value']
    if not usage:
        return None, 'compute usage is building — reload shortly'
    return usage, ''


def _compute_usage(request):
    """Plot/API resource data for the request's exact date range."""
    selection, error = _compute_usage_dates(request)
    if error:
        return None, error
    start_date, end_date, bucket = selection
    return _query_compute_usage(
        start_date,
        end_date,
        bucket,
        site=(request.GET.get('site') or '').strip() or None,
        processingtype=_compute_usage_work(request),
    )


def _pool_labels(queue_names):
    """Umbrella name for the OSG pool queues (CRIC catchall osgpool=true):
    'OSG Pool', shown with the queue name beside it wherever the queue
    appears."""
    from ..panda.queries import osg_pool_queues
    pool = set(osg_pool_queues())
    return {name: 'OSG Pool' for name in queue_names if name in pool}


def compute_usage(request):
    """Site-level PanDA core-hour history and interactive production plot.

    The OSG pool queue is the special case: one PanDA queue spanning many
    execute sites, so it alone gets an execute-site breakdown block
    beneath the site table and the umbrella label 'OSG Pool'."""
    today = datetime.now(ZoneInfo(settings.TIME_ZONE)).date()
    work = _compute_usage_work(request)
    selection, error = _compute_usage_dates(request)
    if selection:
        selected_start, selected_end, bucket = selection
        # Keep the standard six-month aggregate in this page. Preset range
        # changes are then pure client-side filtering, not new requests.
        loaded_start = min(selected_start, today - timedelta(days=179))
        loaded_end = max(selected_end, today)
        usage, error = _query_compute_usage(
            loaded_start,
            loaded_end,
            'day',
            series_rollup=True,
            processingtype=work,
        )
        start = str(selected_start)
        end = str(selected_end)
    else:
        usage = None
        bucket = (request.GET.get('bucket') or 'day').strip().lower()
        start = request.GET.get('start') or str(today - timedelta(days=29))
        end = request.GET.get('end') or str(today)
    periods = []
    for days, label in (
        (7, 'Last week'),
        (14, '2 weeks'),
        (30, 'Month'),
        (90, '3 months'),
        (180, '6 months'),
    ):
        period_start = str(today - timedelta(days=days - 1))
        period_end = str(today)
        periods.append({
            'label': label,
            'start': period_start,
            'end': period_end,
            'active': start == period_start and end == period_end,
        })
    usage = usage or {}
    if usage:
        from ..panda.queries import queue_types
        by_site = usage.get('by_site') or []
        labels = _pool_labels([row['site'] for row in by_site])
        execute_sites = usage.get('execute_sites') or {}
        types = queue_types()
        for row in by_site:
            row['label'] = labels.get(row['site'], '')
            # The pool row expands inline into these, in the table itself.
            row['execute_sites'] = execute_sites.get(row['site'], [])
            # Test queues stay out unless ticked: anything CRIC types as
            # neither production nor unified (a unified queue serves both
            # job classes and carries the production load: BNL_OSG_PanDA_1
            # ran 20,000 jobs in the week to 9/16 and read as a test queue
            # under the earlier production-only rule), and queues named as
            # test, CI, dev, pilot-test, or IRI trials.
            name = row['site']
            row['is_test'] = (types.get(name, 'production') not in ('production', 'unified')
                              or bool(re.search(r'test|_ci$|_dev$|pilotest|_iri$',
                                                name, re.IGNORECASE)))
    return render(request, 'monitor_app/compute_usage.html', {
        'error': error,
        'usage': usage,
        'include_test': (request.GET.get('test') or '').strip() in ('1', 'true', 'yes'),
        'default_start': str(today - timedelta(days=29)),
        'default_end': str(today),
        'start': start,
        'end': end,
        'bucket': bucket,
        'periods': periods,
        'work': work,
        'work_label': COMPUTE_USAGE_WORK.get(work, ''),
        'work_options': COMPUTE_USAGE_WORK,
    })


def compute_usage_data(request):
    """Plot-ready JSON peer of the compute-usage production page."""
    usage, error = _compute_usage(request)
    if error:
        return JsonResponse({'error': error}, status=400)
    return JsonResponse(usage)


# ── Job list ─────────────────────────────────────────────────────────────────

def _jobs_outcomes_product(days, site, refresh,
                           ended_after=None, ended_before=None,
                           include_closed=False, execsite=None, taskid=None,
                           registration=None, username=None):
    """Completed-job outcome series (finished/failed per bin with
    cumulative integrals) for the jobs page's graphical view, served
    as a cached product; closed jobs only when the page was asked for
    them by status."""
    from ..cached_product import get_product

    def build():
        outcomes = job_outcomes(
            days=days, site=site or None,
            start_time=ended_after, end_time=ended_before,
            include_closed=include_closed, execsite=execsite, taskid=taskid,
            registration=registration, username=username)
        if outcomes.get('error'):
            raise RuntimeError(outcomes['error'])
        return outcomes

    exact_key = (
        f':{ended_after.isoformat()}:{ended_before.isoformat()}'
        if ended_after is not None and ended_before is not None else '')
    return get_product(
        f"jobs_outcomes:v4:{days}:{site or ''}:{execsite or ''}:{taskid or ''}:"
        f"{registration or ''}:{username or ''}{exact_key}"
        f"{':closed' if include_closed else ''}", build,
        ttl_seconds=300, refresh=refresh)


def _jobs_site_pie_product(days, site, refresh,
                           ended_after=None, ended_before=None):
    """The site's final-job-state pie over the window, from Snapper's
    counter blocks (two cuts, seconds), as a cached product.

    The embedded Snapper site-history plot this product carried until
    2026-09-20 is gone: ``embed_context`` reads every snap of the window
    into the web worker, about 65 s and 3 GB for a week and the same for
    a queue with ten jobs as for one with 400,000; the 7-day jobs page
    and the 14-day queue page together took the host into an OOM kill
    (job 3492628's queue, 13:30 ET). The Site focus page in Snapper
    remains the place for the history, by its link."""
    from django.utils import timezone as dj_timezone

    from ..cached_product import get_product
    from ..snapper_providers import panda_site_outcomes_pie

    def build():
        end = ended_before or dj_timezone.now()
        start = ended_after or (end - timedelta(days=days))
        return panda_site_outcomes_pie(site, start, end, size=270)

    exact_key = (
        f':{ended_after.isoformat()}:{ended_before.isoformat()}'
        if ended_after is not None and ended_before is not None else '')
    return get_product(
        f'snapper_site_pie:v1:epicprod:site:{site}:{days}{exact_key}',
        build,
        ttl_seconds=300, refresh=refresh)


def panda_jobs_list(request):
    days = _get_jobs_days(request)
    ended_after, ended_before = _get_ended_window(request)
    selected_site = request.GET.get('site', '')
    selected_execsite = request.GET.get('execsite', '')
    selected_registration = ('incomplete' if request.GET.get('registration') == 'incomplete' else '')
    # A task id is a number; anything else filters nothing.
    selected_taskid = request.GET.get('taskid', '').strip()
    if not selected_taskid.isdigit():
        selected_taskid = ''
    # The request is examined before anything is built for it: too
    # large an ask is narrowed to its newest slice and the page says so.
    days, ended_after, ended_before, request_notice = _judge_jobs_request(
        days, request.GET.get('status', '') or None,
        request.GET.get('username', '') or None, selected_site or None,
        selected_taskid or None, ended_after, ended_before,
        execsite=selected_execsite or None,
        registration=selected_registration or None)
    if ended_after is not None:
        et = ZoneInfo(settings.TIME_ZONE)
        ended_range_label = (
            f"{ended_after.astimezone(et).strftime('%m-%d %H:%M')}"
            f" – {ended_before.astimezone(et).strftime('%m-%d %H:%M')} ET")
        description = f'Production jobs ending in {ended_range_label}.'
        jobs_window_label = ended_range_label
    else:
        description = f'Production jobs from the {_window_label(days)}.'
        jobs_window_label = _window_label(days)
    # site= takes one queue or several comma-separated: a floor site's live
    # queues together (Torre Wenaus, 2026-10-22).
    site_queues = [q.strip() for q in selected_site.split(',') if q.strip()]
    if site_queues:
        description += '<br>PanDA queue: ' + ', '.join(
            f'<a href="{reverse("monitor_app:epic_queue_detail", args=[q])}">'
            f'<strong>{escape(q)}</strong></a>' for q in site_queues)
    if selected_execsite:
        description += f'<br>Execution queue: <strong>{escape(selected_execsite)}</strong>'
    if request.GET.get('status') == 'queued':
        description += '<br>Queued: defined, waiting, assigned, activated and sent jobs'
    if selected_registration:
        description += '<br>Finished jobs with data registration recorded as pending or unfinished.'
    refresh = request.GET.get('refresh') == '1'
    try:
        outcomes_product = _jobs_outcomes_product(
            days, selected_site, refresh,
            ended_after=ended_after, ended_before=ended_before,
            include_closed=request.GET.get('status', '') == 'closed',
            execsite=selected_execsite or None, taskid=selected_taskid or None,
            registration=selected_registration or None,
            username=request.GET.get('username', '') or None)
        job_outcomes_data = outcomes_product['value'] or {
            'error': 'Outcome history is building — reload shortly.'}
        if outcomes_product['value'] and outcomes_product['built_at']:
            job_outcomes_data = dict(job_outcomes_data)
            job_outcomes_data['built_at_text'] = (
                outcomes_product['built_at']
                .astimezone(ZoneInfo(settings.TIME_ZONE))
                .strftime('%H:%M ET'))
    except Exception as e:                                   # noqa: BLE001
        logger.error('jobs outcomes build failed: %s', e)
        job_outcomes_data = {'error': str(e)}
    job_outcomes_pie = None
    if len(site_queues) == 1 and not (selected_execsite or selected_taskid or selected_registration or request.GET.get('username')):
        try:
            job_outcomes_pie = _jobs_site_pie_product(
                days, selected_site, refresh,
                ended_after=ended_after, ended_before=ended_before)['value']
        except Exception as e:                               # noqa: BLE001
            logger.error('site outcomes pie failed for jobs list: %s', e)

    context = {
        'job_outcomes': job_outcomes_data,
        'job_outcomes_pie': job_outcomes_pie,
        'request_notice': request_notice,
        'table_title': ('PanDA Jobs - Task ' + selected_taskid if selected_taskid
                        else 'PanDA Jobs - ' + selected_execsite if selected_execsite
                        else 'PanDA Jobs'),
        'reload_on_filter_change': True,
        'table_description': description,
        'ajax_url': reverse('monitor_app:panda_jobs_datatable_ajax'),
        'filter_counts_url': reverse('monitor_app:panda_jobs_filter_counts'),
        'columns': JOB_COLUMNS,
        'show_query_count': True,
        'query_count_label': 'jobs',
        'filter_fields': [
            {'name': 'status', 'label': 'Status', 'type': 'select'},
            {'name': 'username', 'label': 'User', 'type': 'select'},
            {'name': 'site', 'label': 'PanDA queue', 'type': 'select'},
            # The floor's site name opens this list; a task narrows it
            # (Torre Wenaus, 2026-10-22).
            {'name': 'taskid', 'label': 'Task', 'type': 'select'},
        ],
        'selected_status': request.GET.get('status', ''),
        'selected_username': request.GET.get('username', ''),
        'selected_site': request.GET.get('site', ''),
        'selected_taskid': selected_taskid,
        'selected_execsite': selected_execsite,
        'selected_registration': selected_registration,
        'ended_after': (ended_after.isoformat()
                        if ended_after is not None else ''),
        'ended_before': (ended_before.isoformat()
                         if ended_before is not None else ''),
        'jobs_window_label': jobs_window_label,
        # Nearest Snapper named window covering this page's day range,
        # for the Snapper view link on the time-window line.
        'snapper_window': ('24h' if days <= 1 else
                           '48h' if days <= 2 else
                           '7d' if days <= 7 else '30d'),
    }
    context.update(_days_context(days, JOBS_DAYS_OPTIONS))
    return render(request, 'monitor_app/panda_jobs_list.html', context)


def panda_jobs_datatable_ajax(request):
    dt = DataTablesProcessor(request, JOB_FIELD_NAMES,
                             default_order_column=0, default_order_direction='desc')
    days = _get_jobs_days(request)
    ended_after, ended_before = _get_ended_window(request)
    status = request.GET.get('status', '') or None
    username = request.GET.get('username', '') or None
    site = request.GET.get('site', '') or None
    taskid = request.GET.get('taskid', '') or None
    reqid = request.GET.get('reqid', '') or None

    order_col = JOB_ORDER_MAP.get(dt.order_column_idx, '"pandaid"')
    order_dir = 'ASC' if dt.order_direction == 'asc' else 'DESC'
    order_by = f'{order_col} {order_dir}'

    rows, total, filtered = list_jobs_dt(
        days=days, status=status, username=username, site=site,
        taskid=taskid, reqid=reqid,
        order_by=order_by, limit=dt.length, offset=dt.start,
        search=dt.search_value or None,
        ended_after=ended_after, ended_before=ended_before,
        execsite=request.GET.get('execsite', '') or None,
        registration=request.GET.get('registration', '') or None,
    )

    window_params = {'days': days}
    for key in ('status', 'username', 'site', 'taskid', 'execsite', 'registration'):
        if request.GET.get(key):
            window_params[key] = request.GET[key]
    if ended_after is not None:
        window_params.update({
            'ended_after': ended_after.isoformat(),
            'ended_before': ended_before.isoformat(),
        })
    data = []
    for job in rows:
        exec_duration = _exec_duration(job)
        job_url = reverse('monitor_app:panda_job_detail', args=[job['pandaid']])
        task_url = reverse('monitor_app:panda_task_detail', args=[job['jeditaskid']]) if job.get('jeditaskid') else None
        jobs_by_user_url = _url_with_query(
            'monitor_app:panda_jobs_list',
            **{**window_params, 'username': job['produsername']}
        ) if job.get('produsername') else None
        is_pool = job.get('computingsite') in ('BNL_OSG_PanDA_1', 'BNL_OSG_EPIC_PROD_1')
        queue_name = (job.get('destinationsite') or '—') if is_pool else job.get('computingsite') or ''
        queue_params = {**window_params, 'site': job.get('computingsite')}
        if job.get('destinationsite') and is_pool:
            queue_params['execsite'] = job['destinationsite']
        jobs_by_site_url = _url_with_query(
            'monitor_app:panda_jobs_list',
            **queue_params
        ) if job.get('computingsite') else None
        jobs_by_status_url = _url_with_query(
            'monitor_app:panda_jobs_list',
            **{**window_params, 'status': job['jobstatus']}
        ) if job.get('jobstatus') else None

        data.append([
            f'<a href="{job_url}">{job["pandaid"]}</a>',
            f'<a href="{task_url}">{job["jeditaskid"]}</a>' if task_url else str(job.get('jeditaskid', '')),
            f'<a href="{jobs_by_user_url}">{job["produsername"]}</a>' if jobs_by_user_url else '',
            _fill_cell(job['jobstatus'], job['jobstatus'], jobs_by_status_url) if job.get('jobstatus') else '',
            f'<a href="{jobs_by_site_url}" title="PanDA queue: {escape(job["computingsite"])}">{escape(queue_name)}</a>' if jobs_by_site_url else '',
            _linkify(job.get('transformation', '') or ''),
            _fmt_dt(job.get('creationtime')),
            _fmt_dt(job.get('endtime')),
            _duration_text(exec_duration),
            str(job.get('corecount', '') or ''),
        ])

    return dt.create_response(data, total, filtered)


def panda_jobs_filter_counts(request):
    days = _get_jobs_days(request)
    ended_after, ended_before = _get_ended_window(request)
    status = request.GET.get('status', '') or None
    username = request.GET.get('username', '') or None
    site = request.GET.get('site', '') or None
    taskid = request.GET.get('taskid', '') or None
    reqid = request.GET.get('reqid', '') or None

    counts = job_filter_counts(days=days, status=status, username=username,
                               site=site, taskid=taskid, reqid=reqid,
                               ended_after=ended_after,
                               ended_before=ended_before,
                               execsite=request.GET.get('execsite', '') or None,
                               registration=request.GET.get('registration', '') or None)
    return JsonResponse({'filter_counts': counts})


# ── Task list ────────────────────────────────────────────────────────────────

def _production_queues():
    try:
        from swf_epicprod.front import regulated_queues
        return regulated_queues()
    except Exception:  # noqa: BLE001
        logger.exception('production queues unreadable')
        return []


def panda_tasks_list(request):
    days = _get_days(request)
    from ..middleware import is_tunnel_request
    from ..models import PandaQueue

    context = {
        'table_title': 'PanDA Tasks',
        # The retry's target queue choices: the cached PanDA queue
        # inventory, the names the retry validator accepts.
        'panda_queue_names': list(
            PandaQueue.objects.exclude(queue_name__in=settings.CANARY_CLOSED_QUEUES)
            .order_by('queue_name').values_list('queue_name', flat=True)),
        # A Move's targets: the production queues (front.queues).
        'production_queues': _production_queues(),
        'table_description': f'JEDI tasks from the last {days} days.',
        'ajax_url': reverse('monitor_app:panda_tasks_datatable_ajax'),
        'filter_counts_url': reverse('monitor_app:panda_tasks_filter_counts'),
        'columns': TASK_COLUMNS,
        'show_query_count': True,
        'query_count_label': 'tasks',
        'filter_fields': [
            {'name': 'status', 'label': 'Status', 'type': 'select'},
            {'name': 'username', 'label': 'User', 'type': 'select'},
            {'name': 'processingtype', 'label': 'Processing type', 'type': 'select'},
            {'name': 'queue', 'label': 'Queue', 'type': 'select'},
        ],
        'selected_status': request.GET.get('status', ''),
        'selected_username': request.GET.get('username', ''),
        'selected_processingtype': request.GET.get('processingtype', ''),
        'selected_queue': request.GET.get('queue', ''),
        'bulk_controls_operable': (
            request.user.is_authenticated and not is_tunnel_request(request)),
    }
    context.update(_days_context(days))
    return render(request, 'monitor_app/panda_tasks_list.html', context)


def _format_task_row(task, days, *, controls_operable):
    """Render one task row, including its bulk-action selection contract."""
    task_url = reverse('monitor_app:panda_task_detail', args=[task['jeditaskid']])
    tasks_by_user_url = _url_with_query('monitor_app:panda_tasks_list', days=days, username=task['username']) if task.get('username') else None
    tasks_by_status_url = _url_with_query('monitor_app:panda_tasks_list', days=days, status=task['status']) if task.get('status') else None

    # Truncate taskname for display; escape user-influenced values so a
    # name containing quotes or markup cannot break out of the cell.
    taskname_display = task.get('taskname', '') or ''
    if len(taskname_display) > 80:
        taskname_display = taskname_display[:77] + '...'
    taskname_display = escape(taskname_display)
    taskname_title = escape(task.get('taskname', '') or '')
    username_html = escape(task.get('username', '') or '')

    comp_pr = task.get('computed_progress')
    comp_pr_str = f'{comp_pr}%' if comp_pr is not None else ''

    comp_fr = task.get('computed_failurerate')
    comp_fr_str = f'{comp_fr * 100:.1f}%' if comp_fr is not None else ''

    comp_ffr = task.get('computed_finalfailurerate')
    comp_ffr_str = f'{comp_ffr * 100:.1f}%' if comp_ffr is not None else ''

    avg_rs = task.get('avg_retries_success')
    avg_rs_str = f'{avg_rs:.2f}' if avg_rs is not None else ''

    site = task.get('site') or ''
    tasks_by_queue_url = (_url_with_query('monitor_app:panda_tasks_list',
                                          days=days, queue=site)
                          if site else None)
    queue_cell = (f'<a href="{tasks_by_queue_url}">{escape(site)}</a>'
                  if site else '<span class="text-muted">unpinned</span>')

    processingtype = task.get('processingtype') or ''
    processingtype_html = escape(processingtype)
    processingtype_display = (
        f'<span class="badge bg-warning text-dark">{processingtype_html}</span>'
        if 'test' in processingtype.lower()
        else processingtype_html
    )
    task_status = str(task.get('status') or '').lower()
    eligible = {
        op: task_status in statuses
        for op, statuses in BULK_OPERATION_STATUSES.items()
    }
    actionable = any(eligible.values())
    checkbox_disabled = not controls_operable or not actionable
    eligible_attrs = ' '.join(
        f'data-{op.replace("_", "-")}-eligible="{1 if ok else 0}"'
        for op, ok in eligible.items())
    checkbox = (
        f'<input type="checkbox" class="panda-task-select" '
        f'data-task-id="{int(task["jeditaskid"])}" '
        f'{eligible_attrs} '
        f'aria-label="Select PanDA task {int(task["jeditaskid"])}"'
        f'{" disabled" if checkbox_disabled else ""}>'
    )

    return [
        checkbox,
        f'<a href="{task_url}">{task["jeditaskid"]}</a>',
        f'<a href="{task_url}" title="{taskname_title}">{taskname_display}</a>',
        _fill_cell(task['status'], task['status'], tasks_by_status_url) if task.get('status') else '',
        processingtype_display,
        queue_cell,
        f'<a href="{tasks_by_user_url}">{username_html}</a>' if tasks_by_user_url else '',
        _fmt_dt(task.get('creationdate')),
        _fmt_dt(task.get('modificationtime')),
        comp_pr_str,
        _fill_cell(task.get('nactive', 0), 'running') if task.get('nactive', 0) else 0,
        _fill_cell(task.get('nfinished', 0), 'finished') if task.get('nfinished', 0) else 0,
        _fill_cell(task.get('nfailed', 0), 'failed') if task.get('nfailed', 0) else 0,
        _fill_cell(task.get('nrunning', 0), 'running') if task.get('nrunning', 0) else 0,
        task.get('nretries', 0),
        avg_rs_str,
        comp_fr_str,
        _fill_cell(task.get('nfinalfailed', 0), 'failed') if task.get('nfinalfailed', 0) else 0,
        comp_ffr_str,
    ]


def _build_tasks_window_product(days, status=None):
    """Builder for the cached tasks-window product: the raw task record
    per row. Cells render at SERVE time in request context — a builder
    can run in a background thread with no script prefix, and rendered
    reverse() links stored from there are dead (CLAUDE.md)."""
    window = build_tasks_window(days=days, cap=TASKS_WINDOW_CAP, status=status)
    rows = [{'raw': task} for task in window['tasks']]
    return {'rows': rows, 'count': window['count'],
            'truncated': window['truncated'], 'days': days}


def _window_sort_key(value):
    """Normalize a raw value for in-process column sorting. Dates are ISO
    strings (lexical == chronological); strings compare case-insensitively."""
    if isinstance(value, str):
        return value.lower()
    return value


def panda_tasks_datatable_ajax(request):
    from ..cached_product import get_product
    from ..middleware import is_tunnel_request

    dt = DataTablesProcessor(request, TASK_FIELD_NAMES,
                             default_order_column=0, default_order_direction='desc')
    days = _get_days(request)
    status = request.GET.get('status', '') or None
    product = get_product(
        f'panda_tasks_window:v3:{days}:{status or ""}',
        lambda: _build_tasks_window_product(days, status=status),
        ttl_seconds=TASKS_WINDOW_TTL_SECONDS,
        refresh=request.GET.get('refresh') == '1',
    )
    value = product['value'] or {}
    rows = value.get('rows') or []
    total = len(rows)
    product_extra = {
        'product_built_at': (product['built_at'].isoformat()
                             if product['built_at'] else None),
        'product_age_seconds': product['age_seconds'],
        'product_refreshing': product['refreshing'],
    }

    # Equality filters over the raw record; '__blank__' selects NULL/empty.
    # The queue filter reads the task's pinned queue (the site field).
    for key in ('status', 'username', 'processingtype', 'queue'):
        wanted = request.GET.get(key, '') or None
        if wanted is None:
            continue
        field = 'site' if key == 'queue' else key
        if wanted == '__blank__':
            rows = [r for r in rows if not (r['raw'].get(field) or '')]
        else:
            rows = [r for r in rows if (r['raw'].get(field) or '') == wanted]

    search = (dt.search_value or '').strip().lower()
    if search:
        rows = [r for r in rows
                if any(search in str(r['raw'].get(f) or '').lower()
                       for f in TASKS_WINDOW_SEARCH_FIELDS)]
    filtered = len(rows)

    # Sort on the raw column value; rows missing the value go last in
    # either direction (parity with the retired SQL NULLS LAST).
    idx = dt.order_column_idx
    col = TASK_FIELD_NAMES[idx] if 0 <= idx < len(TASK_FIELD_NAMES) else 'jeditaskid'
    reverse = dt.order_direction != 'asc'
    present = [r for r in rows if r['raw'].get(col) not in (None, '')]
    missing = [r for r in rows if r['raw'].get(col) in (None, '')]
    present.sort(key=lambda r: _window_sort_key(r['raw'].get(col)), reverse=reverse)
    rows = present + missing

    if dt.length and dt.length > 0:
        page = rows[dt.start:dt.start + dt.length]
    else:
        page = rows[dt.start:] if dt.start else rows

    controls_operable = (
        request.user.is_authenticated and not is_tunnel_request(request))
    data = [
        _format_task_row(r['raw'], days, controls_operable=controls_operable)
        for r in page
    ]
    return dt.create_response(data, total, filtered, extra=product_extra)


def panda_tasks_filter_counts(request):
    days = _get_days(request)
    status = request.GET.get('status', '') or None
    username = request.GET.get('username', '') or None
    processingtype = request.GET.get('processingtype', '') or None
    workinggroup = request.GET.get('workinggroup', '') or None
    queue = request.GET.get('queue', '') or None

    counts = task_filter_counts(days=days, status=status,
                                username=username,
                                processingtype=processingtype,
                                workinggroup=workinggroup,
                                queue=queue)
    return JsonResponse({'filter_counts': counts})


# ── Job detail ───────────────────────────────────────────────────────────────

def panda_job_detail(request, pandaid):
    # The batch record is read from the captured copy on disk, so asking for
    # it costs a file read rather than a fetch, and it is the only whole
    # account of a job that never started (docs/ERROR_ATTRIBUTION.md).
    # fetch_remote=False for the same reason: the Perlmutter log listing is
    # read from the copy captured off the request path, never fetched here.
    data = study_job(int(pandaid), include_batch_reason=True,
                     include_log_analysis=False, fetch_remote=False)
    if 'error' in data:
        return render(request, 'monitor_app/panda_job_detail.html',
                      {'error': data['error'], 'pandaid': pandaid})
    _tag_panda_utc(data)
    data['pandaid'] = pandaid
    job = data.get('job') or {}
    job['transformation_is_url'] = (job.get('transformation') or '').startswith(('http://', 'https://'))
    trf = job.get('transformation') or ''
    if 'pandaserver-doma.cern.ch/trf/' in trf:
        job['transformation_view_url'] = _panda_view_text_url(trf)
    if job.get('jeditaskid'):
        data['pcs_task'] = _pcs_task_for_panda_task(data.get('task') or job)
    # A job waiting to be fetched has no worker and no worker logs; why it
    # waits is the harvester's last fetch for its queue.
    if job.get('jobstatus') in ('activated', 'defined', 'assigned') and job.get('computingsite'):
        try:
            data['harvester_fetch'] = _reported_harvester(job['computingsite'])
        except Exception as e:                               # noqa: BLE001
            logger.error('harvester fetch reading failed for job %s: %s', pandaid, e)
    data['job_record_items'] = [
        {'name': key, 'value': '' if value is None else value}
        for key, value in sorted((data.get('job_record') or {}).items())
    ]
    # The allocation the job ran in, for the pilot occupancy plot; the
    # link outlives the harvester's worker record.
    h = data.get('harvester') or {}
    if h.get('harvesterid') and h.get('workerid') is not None:
        data['allocation_ref'] = {'harvesterid': h['harvesterid'], 'workerid': int(h['workerid'])}
    else:
        from ..panda.queries import allocation_of_job
        ref = allocation_of_job(pandaid)
        if ref:
            data['allocation_ref'] = {'harvesterid': ref[0], 'workerid': ref[1]}
    data['job_parameter_items'] = [
        {'label': label, 'value': job.get(key)}
        for label, key in (
            ('Special handling', 'specialhandling'),
            ('Attempt number', 'attemptnr'),
            ('CPU consumption time (s)', 'cpuconsumptiontime'),
            ('Job metrics', 'jobmetrics'),
            ('Job parameters', 'jobparameters'),
            ('Pilot ID', 'pilotid'),
            ('Batch ID', 'batchid'),
        )
        if job.get(key) not in (None, '')
    ]
    for item in data['job_parameter_items']:
        # pilotid is '<stdout url>|<type>|<mode>|<version>': only the first
        # element is a link; the rest stays as text beside it.
        if item['label'] == 'Pilot ID' and '|' in str(item['value']):
            url, _, rest = str(item['value']).partition('|')
            if url in (data.get('dead_log_urls') or []):
                # The file behind it is purged or never existed: text, no link.
                item['dead'] = True
            elif url.startswith(('http://', 'https://')):
                item['url'] = url
                item['rest'] = '|' + rest
    data.update(inventory_for_job_context(data))
    data['epicprod_diagnosis'] = diagnosis_for_study_data(
        data, epicprod_job=data.get('epicprod_job'))
    # A crashed job's card names its segfault-catalog signature, a memory
    # signature's representative its memory signature; swfdb only.
    epicprod_job = data.get('epicprod_job')
    if epicprod_job is not None and epicprod_job.phase in ('payload_crash', 'payload_memory'):
        from ..segfaults import signature_for_job
        data['crash_signature'] = signature_for_job(pandaid)
    return render(request, 'monitor_app/panda_job_detail.html', data)


def epicprod_job_refresh(request, pandaid):
    if request.method != 'POST':
        return redirect('monitor_app:panda_job_detail', pandaid=pandaid)
    msg = {
        'msg_type': 'sync_epicprod_inventory',
        'namespace': 'prodops',
        'pandaid': str(pandaid),
    }
    triggered = False
    try:
        triggered = ActiveMQConnectionManager().send_message(
            '/queue/epicprod.ops', json.dumps(msg))
    except Exception as e:
        logger.error("epicprod inventory refresh trigger failed for job %s: %s", pandaid, e)
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        status = 202 if triggered else 502
        return JsonResponse({'ok': triggered, 'queued': triggered, 'pandaid': pandaid},
                            status=status)
    return redirect('monitor_app:panda_job_detail', pandaid=pandaid)


# ── View text (transformation script viewer) ────────────────────────────────

def _is_panda_trf_url(url):
    parsed = urlparse(url)
    return (
        parsed.scheme == 'https'
        and parsed.netloc.lower() == 'pandaserver-doma.cern.ch'
        and parsed.path.startswith('/trf/')
    )


def _trf_cache_paths(url):
    cache_root = getattr(settings, 'SWF_TMP_DIR', '/data/swf-tmp')
    cache_dir = os.path.join(cache_root, 'panda-trf')
    key = hashlib.sha256(url.encode('utf-8')).hexdigest()
    return {
        'dir': cache_dir,
        'raw': os.path.join(cache_dir, f'{key}.bin'),
        'text': os.path.join(cache_dir, f'{key}.txt'),
        'url': os.path.join(cache_dir, f'{key}.url'),
    }


def _write_file_atomic(path, mode, data):
    tmp_path = f'{path}.tmp'
    with open(tmp_path, mode) as handle:
        handle.write(data)
    os.replace(tmp_path, path)


def _transformation_filename(url):
    parsed = urlparse(url)
    name = os.path.basename(parsed.path.rstrip('/')) or 'transformation'
    return ''.join(ch if ch.isalnum() or ch in ('-', '_', '.') else '_' for ch in name)


def _extract_trf_text(data):
    import io
    import zipfile

    parts = []
    lines = []
    for line in data.split(b'\n'):
        try:
            lines.append(line.decode('utf-8'))
        except UnicodeDecodeError:
            break
    if lines:
        parts.append(f'=== Shell header ({len(lines)} lines) ===\n')
        parts.append('\n'.join(lines))

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for name in zf.namelist():
                try:
                    content = zf.read(name).decode('utf-8')
                    parts.append(f'\n\n=== {name} ===\n')
                    parts.append(content)
                except UnicodeDecodeError:
                    parts.append(f'\n\n=== {name} (binary, skipped) ===\n')
                except KeyError as e:
                    parts.append(f'\n\n=== {name} (missing: {e}) ===\n')
    except zipfile.BadZipFile:
        if not parts:
            parts.append(data.decode('utf-8', errors='replace'))

    return ''.join(parts)


def _transformation_text_response(text, url, cache_status):
    title = _transformation_filename(url)
    html = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>{escape(title)}</title>
  <style>
    body {{
      margin: 0;
      background: #fff;
      color: #111;
      font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      font-size: 16px;
    }}
    header {{
      padding: 0.75rem 1rem;
      border-bottom: 1px solid #d0d7de;
      background: #f6f8fa;
    }}
    h1 {{
      margin: 0 0 0.35rem 0;
      font-size: 1.25rem;
      font-weight: 600;
    }}
    a {{
      color: #005ea8;
    }}
    pre {{
      margin: 0;
      padding: 1rem;
      white-space: pre-wrap;
      word-break: break-word;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
      font-size: 14px;
      line-height: 1.35;
    }}
  </style>
</head>
<body>
  <header>
    <h1>{escape(title)}</h1>
    <a href="{escape(url)}">{escape(url)}</a>
  </header>
  <pre>{escape(text)}</pre>
</body>
</html>
"""
    response = HttpResponse(html, content_type='text/html; charset=utf-8')
    response['X-PanDA-TRF-Cache'] = cache_status
    return response


def panda_view_text(request):
    """Fetch a PanDA transformation URL — self-extracting zip with embedded scripts.

    Extracts the bash header and all text files from the zip, presents them
    as readable plain text.
    """
    import httpx

    url = request.GET.get('url', '')
    if not url or not _is_panda_trf_url(url):
        return HttpResponse('Missing or invalid url parameter', status=400,
                            content_type='text/plain')

    paths = _trf_cache_paths(url)
    try:
        if os.path.exists(paths['text']):
            with open(paths['text'], 'r', encoding='utf-8') as handle:
                return _transformation_text_response(handle.read(), url, 'HIT')
    except OSError as e:
        logger.error("failed reading cached transformation text for %s: %s", url, e)
        return HttpResponse(f'Failed to read cached transformation text: {e}', status=500,
                            content_type='text/plain')

    try:
        if os.path.exists(paths['raw']):
            with open(paths['raw'], 'rb') as handle:
                data = handle.read()
        else:
            resp = httpx.get(url, timeout=30, follow_redirects=True)
            resp.raise_for_status()
            data = resp.content
            os.makedirs(paths['dir'], exist_ok=True)
            _write_file_atomic(paths['raw'], 'wb', data)
            _write_file_atomic(paths['url'], 'w', url)
    except Exception as e:
        logger.error("failed fetching transformation %s: %s", url, e)
        return HttpResponse(f'Failed to fetch: {e}', status=502,
                            content_type='text/plain')

    try:
        text = _extract_trf_text(data)
        os.makedirs(paths['dir'], exist_ok=True)
        _write_file_atomic(paths['text'], 'w', text)
    except Exception as e:
        logger.error("failed extracting transformation %s: %s", url, e)
        return HttpResponse(f'Failed to extract transformation text: {e}', status=500,
                            content_type='text/plain')

    return _transformation_text_response(text, url, 'MISS')


# ── Payload log (clean, from the Rucio log tarball via the prod-ops agent) ────

def _payload_log_pending_page(message, pandaid, script_name):
    """202 page for a payload log still being fetched by the prod-ops agent.

    Holds an EventSource on the SSE relay (payload_log_ready) and, when the agent
    signals this job's log is ready, fetches and shows it in place — no manual
    refresh and no reload loop. An immediate check catches an event that fired
    before the stream connected; one slow check is the backstop. The stream URL
    carries the app's SCRIPT_NAME so swf-remote's body rewrite re-points it to
    /prod/ for the external face. See docs/SSE_PUSH.md.
    """
    from django.utils.html import escape
    stream = f"{script_name}/api/messages/stream/?msg_types=payload_log_ready"
    html = f"""<!doctype html><html><head><meta charset="utf-8">
<title>Retrieving payload log…</title>
<style>body{{font-family:system-ui;font-size:15px;background:#1e1e1e;color:#ddd;padding:1.5rem}}
pre{{white-space:pre-wrap;font-size:15px}} .note{{color:#8ab4f8}}</style></head>
<body>
<pre id="plog-msg">{escape(message)}</pre>
<p class="note" id="plog-status">Retrieving from Rucio — the log will appear here automatically.</p>
<script>
const PANDAID="{escape(str(pandaid))}";
const STREAM="{escape(stream)}";
const SELF=window.location.href;
let done=false, es=null;
async function check(){{
  if(done) return;
  try{{
    const r=await fetch(SELF, {{headers:{{'Accept':'text/plain'}}}});
    if(r.status!==202){{                         // 200 log, or a terminal error page
      done=true;
      document.getElementById('plog-msg').textContent=await r.text();
      document.getElementById('plog-status').textContent='';
      if(es) es.close();
    }}
  }}catch(e){{}}
}}
es=new EventSource(STREAM);
es.addEventListener('payload_log_ready', (ev)=>{{
  try{{ const d=JSON.parse(ev.data); if(String(d.pandaid)===PANDAID) check(); }}catch(e){{}}
}});
check();                      // immediate: catch an event that fired before connect
setTimeout(check, 25000);     // backstop: one slow check if the event is missed
</script>
</body></html>"""
    return HttpResponse(html, status=202, content_type='text/html; charset=utf-8')


def panda_payload_log(request, pandaid):
    """Serve a job's clean payload log from the prod-ops cache.

    On a cache hit, return the extracted log members as text. On a miss, publish
    a fetch request to the production-operations agent (/queue/epicprod.ops) —
    which holds the Rucio proxy and does the xrootd pull — and ask the user to
    refresh. The web tier never touches the proxy or xrootd; it only reads the
    world-readable cache. See docs/EPICPROD_OPS.md.
    """
    data = study_job(int(pandaid), include_log_analysis=False)
    if 'error' in data:
        return HttpResponse(f"job {pandaid}: {data['error']}\n",
                            status=404, content_type='text/plain; charset=utf-8')
    job = data.get('job') or {}
    log_file = data.get('log_file') or {}
    jeditaskid = job.get('jeditaskid')
    scope = log_file.get('scope')
    lfn = log_file.get('lfn')
    if not (jeditaskid and scope and lfn):
        return HttpResponse(
            f"job {pandaid}: no Rucio log dataset registered (job may not be complete yet).\n",
            status=404, content_type='text/plain; charset=utf-8')

    cache_root = getattr(settings, 'SWF_TMP_DIR', '/data/swf-tmp')
    jobdir = os.path.join(cache_root, 'panda-logs', str(jeditaskid), str(pandaid))
    force = bool(request.GET.get('force'))
    max_attempts = getattr(settings, 'EPICPROD_MAX_FETCH_ATTEMPTS', 3)

    # Cache hit: the doer writes '.done' last, so this is only true once the dir
    # is fully populated — never keyed on a single member (a log may lack stdout).
    if not force and os.path.isfile(os.path.join(jobdir, '.done')):
        parts = []
        for part in cached_payload_log_parts(jeditaskid, pandaid):
            parts.append(f"===== {part['name']} =====\n{part['text']}\n")
        return HttpResponse(''.join(parts) or '(log cached but empty)\n',
                            content_type='text/plain; charset=utf-8')

    # Prior-failure marker the agent wrote, if any.
    err = None
    try:
        with open(os.path.join(jobdir, '.error')) as f:
            err = json.load(f)
    except (OSError, ValueError):
        err = None

    # Past the retry cap: surface the failure and stop auto-retrying. ?force=1 overrides.
    if err and not force and err.get('attempts', 0) >= max_attempts:
        return HttpResponse(
            f"Payload log retrieval for job {pandaid} failed {err.get('attempts')} times "
            f"(cap {max_attempts}).\n"
            f"Last error: {err.get('last_error', 'unknown')}\n"
            f"Append ?force=1 to retry, or check the agent / monitor logs.\n",
            status=502, content_type='text/plain; charset=utf-8')

    # Miss (or forced / under-cap retry): ask the prod-ops agent to fetch it.
    # The agent runs under the 'prodops' namespace and filters on it, so every
    # caller must address it explicitly.
    msg = {'msg_type': 'fetch_payload_log', 'namespace': 'prodops',
           'scope': scope, 'lfn': lfn,
           'jeditaskid': str(jeditaskid), 'pandaid': str(pandaid),
           'requested_by': (request.user.username
                            if request.user.is_authenticated else '')}
    if force:
        msg['force'] = True
    try:
        triggered = ActiveMQConnectionManager().send_message(
            '/queue/epicprod.ops', json.dumps(msg))
    except Exception as e:
        logger.error(f"payload-log fetch trigger failed for job {pandaid}: {e}")
        triggered = False

    if not triggered:
        return HttpResponse(
            f"Payload log for job {pandaid} is not cached, and the ops-agent queue "
            f"could not be reached to request it (see monitor logs).\n",
            status=502, content_type='text/plain; charset=utf-8')

    script_name = getattr(settings, 'FORCE_SCRIPT_NAME', '') or request.META.get('SCRIPT_NAME', '')
    if err:
        return _payload_log_pending_page(
            f"Payload log for job {pandaid}: previous attempt failed "
            f"({err.get('last_error', 'unknown')}). "
            f"Retrying (attempt {err.get('attempts', 0) + 1} of {max_attempts})…",
            pandaid, script_name)
    return _payload_log_pending_page(
        f"Payload log for job {pandaid} is not cached yet. "
        f"Requested retrieval from Rucio.",
        pandaid, script_name)


def panda_node_declines(request):
    """Landing declines per worker node: what a node says it cannot do.

    The ban list is a human decision on accumulated evidence, so this page
    is the evidence: how often each node refused a landing, against what it
    produced in the same window, with the node's own reason where the
    payload's report has been filed (swf-epicprod docs/JOB_REPORTING.md).
    """
    try:
        days = max(1, min(int(request.GET.get('days', 14)), 90))
    except (TypeError, ValueError):
        days = 14
    data = node_declines(days=days)
    data['days'] = days
    return render(request, 'monitor_app/panda_node_declines.html', data)


def panda_payload_report(request, pandaid):
    """A job's payload report as the payload wrote it, verbatim JSON.

    The card presents the report shaped for reading; this is the record
    behind it, from the PanDA metatable for a finished job or from the copy
    the sweep filed for a failed one (swf-epicprod docs/JOB_REPORTING.md).
    """
    from monitor_app.models import EpicProdJob
    pandaid = int(pandaid)
    job = EpicProdJob.objects.filter(pandaid=pandaid).only('data').first()
    filed = ((job.data if job else None) or {}).get('payload_report') or {}
    if filed.get('report'):
        body = json.dumps(
            {'source': 'swept from the object store',
             'source_key': filed.get('source_key', ''),
             'filed_at': filed.get('filed_at', ''),
             'report': filed['report']},
            indent=2, default=str)
        return HttpResponse(body, content_type='application/json')

    data = study_job(pandaid, include_log_analysis=False)
    report = (data or {}).get('payload_report')
    if not report:
        return HttpResponse(
            f'{{"error": "job {pandaid} carries no payload report"}}',
            status=404, content_type='application/json')
    return HttpResponse(json.dumps({'source': report.get('source', ''),
                                    'report': report}, indent=2, default=str),
                        content_type='application/json')


def panda_batch_record(request, pandaid):
    """The condor event log captured for a job, verbatim.

    The batch layer's own account of a hold, an eviction or an abort, and
    the only account of a job that never started. What PanDA stores of it
    is cut to a column width; this is the whole of it
    (docs/ERROR_ATTRIBUTION.md, Batch-layer records).
    """
    from monitor_app import batch_records
    record = batch_records.stored(int(pandaid))
    if not record:
        # The same reason the job page gives, from the job's own record.
        data = study_job(int(pandaid), include_log_analysis=False) or {}
        reason = batch_records.why_absent(
            data.get('job') or {},
            has_batchlog=bool((data.get('harvester') or {}).get('batchlog')))
        return HttpResponse(
            f"job {pandaid}: no batch record captured. {reason}\n",
            status=404, content_type='text/plain; charset=utf-8')
    if record['status'] != 'captured':
        return HttpResponse(
            f"job {pandaid}: capture failed: {record['body']}\n",
            status=404, content_type='text/plain; charset=utf-8')
    return HttpResponse(record['body'],
                        content_type='text/plain; charset=utf-8')


def panda_allocation_detail(request, harvesterid, workerid):
    """One batch allocation (a harvester worker) and the jobs its pilots
    ran, drawn on the Event Service occupancy plot: what every pilot of
    the allocation did from the batch start to its end. The timeline is
    kept in the product store as first built (workers.allocation_product),
    so the plot outlives the worker record in PanDA."""
    from ..es_plot import slot_plot_svg
    ctx = {'harvesterid': harvesterid, 'workerid': workerid}
    try:
        product = allocation_product(harvesterid, workerid,
                                     refresh=request.GET.get('refresh') == '1')
    except Exception as e:                                    # noqa: BLE001
        logger.error('allocation page %s/%s: %s', harvesterid, workerid, e)
        ctx['error'] = str(e)
        return render(request, 'monitor_app/panda_allocation_detail.html', ctx)
    tl = product.get('value') or {}
    worker = dict(tl.get('worker') or {})
    for key in ('submittime', 'starttime', 'endtime'):
        if isinstance(worker.get(key), str):
            worker[key] = datetime.fromisoformat(worker[key])
    if worker.get('submittime') and worker.get('starttime'):
        ctx['batch_wait_s'] = (worker['starttime'] - worker['submittime']).total_seconds()
    ctx['tl'] = tl
    ctx['worker'] = worker
    ctx['product_built_at'] = product.get('built_at')
    ctx['svg'] = slot_plot_svg(tl)
    ctx['site'] = worker.get('computingsite') or next(
        (u.get('site') for u in tl.get('units') or [] if u.get('site')), '')
    ctx['job_rows'] = sorted(tl.get('units') or [], key=lambda u: (u['start_s'], u['unit_id']))
    return render(request, 'monitor_app/panda_allocation_detail.html', ctx)


def panda_harvester_stdout(request, pandaid):
    """Our copy of the harvester's stdout of a job at a cache-stdout
    queue, whole: the only log such a job leaves, copied before the PanDA
    server's seven-day cache purge (docs/EPICPROD_OPS.md, Harvester
    stdout records)."""
    from monitor_app import harvester_stdout
    record = harvester_stdout.stored(int(pandaid))
    if not record:
        return HttpResponse(
            f"job {pandaid}: no harvester stdout copy. The capture keeps failed jobs of the "
            f"cache-stdout queues (finished jobs when switched on), hourly; a job older than the "
            f"capture, or one the cache had already let go, has none.\n",
            status=404, content_type='text/plain; charset=utf-8')
    if record['status'] != 'captured':
        return HttpResponse(f"job {pandaid}: capture failed: {record['body']}\n",
                            status=404, content_type='text/plain; charset=utf-8')
    header = (f"# harvester stdout of PanDA job {pandaid}, our copy\n"
              f"# source: {record.get('source')}\n# captured: {record.get('captured_at')}\n"
              f"# bytes: {record['bytes']}\n\n")
    return HttpResponse(header + record['body'], content_type='text/plain; charset=utf-8')


# ── Task detail ──────────────────────────────────────────────────────────────

# The task page's Event Service summary is rebuilt behind the page when
# older than this (es_task_summary:v1:<task>, docs/CACHED_PRODUCTS.md).
ES_TASK_SUMMARY_TTL_S = 300


def panda_task_detail(request, jeditaskid):
    task = get_task(int(jeditaskid))
    if isinstance(task, dict) and 'error' in task:
        return render(request, 'monitor_app/panda_task_detail.html',
                      {'error': task['error'], 'jeditaskid': jeditaskid})
    _tag_panda_utc(task)
    pcs_task = _pcs_task_for_panda_task(task)
    panda_tasks_row = _panda_tasks_row_for_jeditaskid(jeditaskid)

    def _task_transformation_url(value):
        transpath = (value or '').strip()
        if not transpath:
            return ''
        if transpath.startswith(('http://', 'https://')):
            return (
                _panda_view_text_url(transpath)
                if 'pandaserver-doma.cern.ch/trf/' in transpath else transpath
            )
        return _panda_view_text_url(
            'https://pandaserver-doma.cern.ch/trf/user/'
            + quote(transpath.strip('/'), safe='')
        )

    transpath = task.get('transpath') or ''
    if transpath:
        task['transformation_view_url'] = _task_transformation_url(transpath)

    # Get jobs for this task
    jobs_data = list_jobs(taskid=int(jeditaskid), days=90, limit=200)
    jobs = jobs_data.get('jobs', []) if not jobs_data.get('error') else []
    summary = jobs_data.get('summary', {}) if not jobs_data.get('error') else {}
    completion_details = job_completion_details([job.get('pandaid') for job in jobs])
    from ..models import EpicProdJob, PandaTaskOperation
    from ..middleware import is_tunnel_request
    from ..panda.operations import operation_controls, serialize_operation
    epicprod_jobs = {
        row.pandaid: row
        for row in EpicProdJob.objects.filter(
            pandaid__in=[job.get('pandaid') for job in jobs if job.get('pandaid')]
        )
    }
    for job in jobs:
        job.update(completion_details.get(job.get('pandaid'), {}))
        epicprod_job = epicprod_jobs.get(job.get('pandaid'))
        if epicprod_job and epicprod_job.failure_summary:
            job['epicprod_phase'] = epicprod_job.phase
            job['epicprod_failure_summary'] = epicprod_job.failure_summary
    _tag_panda_utc(jobs)
    task_record = task.get('task_record') or {}
    task_record_items = [
        {
            'name': key,
            'value': '' if value is None else value,
            'href': _task_transformation_url(value) if key == 'transpath' else '',
        }
        for key, value in sorted(task_record.items())
    ]
    requested_resource_items = [
        {'label': label, 'value': value}
        for label, value in (
            ('Container', task_record.get('container_name')),
            ('Cores', task_record.get('corecount') or task.get('corecount')),
            ('RAM', _unit_value(task_record.get('ramcount'), task_record.get('ramunit'))),
            ('Walltime', _unit_value(task_record.get('walltime'), task_record.get('walltimeunit'), default_unit='s')),
            ('Work disk', _unit_value(task_record.get('workdiskcount'), task_record.get('workdiskunit'))),
            ('Resource type', task_record.get('resource_type') or task_record.get('resourcetype')),
            ('Site', task_record.get('site') or task.get('site')),
        )
        if value not in (None, '')
    ]
    # PanDA attributes every command to the DN of the issuing credential,
    # so agent-executed operations read as the credential holder in
    # errordialog. When the durable operation record identifies the real
    # requester, render the system as the actor and the requester by name.
    errordialog_display = str(task.get('errordialog') or '')
    dialog_match = re.match(
        r'^(pause|resume|retry|incexec|finish|kill)\s+by\s+', errordialog_display)
    if dialog_match:
        verb_operations = {
            'pause': 'pause', 'resume': 'resume', 'finish': 'finish',
            'kill': 'finish', 'retry': 'retry_failures',
            'incexec': 'retry_failures',
        }
        attributed_op = (PandaTaskOperation.objects
                         .filter(jedi_task_id=int(jeditaskid),
                                 operation=verb_operations[dialog_match.group(1)])
                         .exclude(status__in=('failed', 'timeout'))
                         .order_by('-requested_at')
                         .first())
        if attributed_op and attributed_op.requested_by:
            errordialog_display = (
                f'{dialog_match.group(1)} by epicprod. '
                f'Requested by {attributed_op.requested_by}')

    pending_operation = (PandaTaskOperation.objects
                         .filter(
                             jedi_task_id=int(jeditaskid),
                             status__in=PandaTaskOperation.PENDING_STATUSES)
                         .first())
    task_operation_controls = operation_controls(
        task,
        authenticated=request.user.is_authenticated,
        internal_monitor=not is_tunnel_request(request),
        pending=pending_operation,
    )

    # A PanDA task submitted outside PCS and linked to its PCS task by name
    # only is moved into PCS from this page ("Move this task to PCS",
    # swf-epicprod docs/JEDI_INTEGRATION.md § Residual rerun). The readiness
    # read is database-only; a failure here never takes the page down.
    pcs_adopt = None
    if pcs_task is not None:
        try:
            from pcs.services import prodtask_adopt_readiness
            pcs_adopt = prodtask_adopt_readiness(pcs_task)
        except Exception:
            logger.exception("PCS adopt readiness failed for PanDA task %s",
                             jeditaskid)
            pcs_adopt = {'applicable': True, 'eligible': False,
                         'blocked': 'the readiness check failed; see the server log',
                         'jedi_task_id': jeditaskid, 'config': None}
    # Event Service facts across the task: the range counts by status and
    # events done against requested, one query on jedi_events. Only for a
    # task the flag marks as ES.
    event_service = None
    if task.get('eventservice'):
        from ..panda.queries import event_service_task_summary, es_events_per_range
        from ..panda.constants import ES_JOB_FLAVORS
        try:
            flavor = int(task.get('eventservice') or 0)
        except (TypeError, ValueError):
            flavor = 0
        from ..panda.queries import task_harness_rollup
        from ..cached_product import get_product
        task_id = int(jeditaskid)
        consumer_ids = [j['pandaid'] for j in jobs if j.get('pandaid')]
        # The range record and the harness rollup read every range row and
        # job report of the task: about two minutes for a fine-grained task
        # of 20 million rows (42226), past the proxy's 60 s. Served as a
        # cached product, built behind the page (docs/CACHED_PRODUCTS.md).
        # Its own name: ``summary`` above is the job-status count the Jobs
        # header shows.
        es_product = get_product(
            f'es_task_summary:v1:{task_id}',
            lambda: {'ranges': event_service_task_summary(task_id, consumer_ids=consumer_ids),
                     'harness': task_harness_rollup(task_id)},
            ES_TASK_SUMMARY_TTL_S, async_first_fill=True)
        value = es_product['value'] or {}
        harness = value.get('harness')
        if isinstance(harness, dict) and harness.get('plots'):
            # The stored product is JSON, which drops the safe-string mark
            # of the SVGs this server drew (slot_plot_svg); restore it so
            # the plots render rather than show as escaped markup.
            from django.utils.safestring import mark_safe
            harness = dict(harness, plots=[
                dict(pl, svg=mark_safe(pl['svg'])) if pl.get('svg') else pl
                for pl in harness['plots']])
        event_service = {
            'flavor': flavor,
            'flavor_name': ES_JOB_FLAVORS.get(flavor, f'flag {flavor}'),
            'events_per_range': es_events_per_range(task.get('splitrule')),
            'ranges': value.get('ranges'),
            'harness': harness,
            'summary_built_at': es_product['built_at'],
            'summary_refreshing': es_product['refreshing'],
        }
    return render(request, 'monitor_app/panda_task_detail.html', {
        'task': task,
        'event_service': event_service,
        'pcs_adopt': pcs_adopt,
        'errordialog_display': errordialog_display,
        'jeditaskid': jeditaskid,
        'pcs_task': pcs_task,
        'panda_tasks_metadata': (panda_tasks_row.metadata if panda_tasks_row else {}),
        'jobs': jobs,
        'job_summary': summary,
        'job_count': len(jobs),
        'payload_rollup': task_payload_rollup(int(jeditaskid)),
        'requested_resource_items': requested_resource_items,
        'task_record_items': task_record_items,
        'task_operation_controls': task_operation_controls,
        'pending_task_operation': (
            serialize_operation(pending_operation)
            if pending_operation else None),
    })


# ── Error summary ────────────────────────────────────────────────────────────

def panda_errors_list(request):
    days = _get_jobs_days(request)
    ended_after, ended_before = _get_ended_window(request)
    if ended_after is not None:
        et = ZoneInfo(settings.TIME_ZONE)
        range_label = (
            f"{ended_after.astimezone(et).strftime('%m-%d %H:%M')}"
            f" – {ended_before.astimezone(et).strftime('%m-%d %H:%M')} ET")
        description = f'Top error patterns across jobs ending in {range_label}.'
    else:
        description = (
            f'Top error patterns across failed jobs in the last {days} days.')
    scope = request.GET.get('execsite') or request.GET.get('site') or ''
    if scope:
        description += f' Queue: {escape(scope)}.'
    context = {
        'table_title': 'PanDA Error Summary',
        'table_description': description,
        'ajax_url': reverse('monitor_app:panda_errors_datatable_ajax'),
        'columns': ERROR_COLUMNS,
        'selected_site': request.GET.get('site', ''),
        'selected_execsite': request.GET.get('execsite', ''),
        'task_filter_parameters': [(key, value) for key, values in request.GET.lists()
                                   if key != 'taskid' for value in values],
        'selected_error_source': request.GET.get('error_source', ''),
        # Default excludes closed (workflow disposals, not actual
        # errors); the chips show every state present with its count.
        'selected_status': request.GET.get('status', '') or 'failed,cancelled',
        'classified': request.GET.get('classified', ''),
        'selected_taskid': request.GET.get('taskid', ''),
        'ended_after': (ended_after.isoformat()
                        if ended_after is not None else ''),
        'ended_before': (ended_before.isoformat()
                         if ended_before is not None else ''),
    }
    without_taskid = request.GET.copy()
    without_taskid.pop('taskid', None)
    context['clear_task_query'] = without_taskid.urlencode()
    context.update(_days_context(days))
    return render(request, 'monitor_app/panda_errors.html', context)


def panda_segfaults(request):
    """The segfault catalog (swf-epicprod docs/SEGFAULT_DIAGNOSIS.md):
    one row per crash signature, from swfdb alone, under the narrowing
    filter of the operations views (monitor_app/narrowing_filter.py)."""
    from ..narrowing_filter import Facet, NarrowingFilter
    from ..reproductions import (REPRODUCTION_STATE_LABELS, REPRODUCTION_STATE_ORDER, attempts,
                                 counts_by_signature, global_counts, reproduction_states)
    from ..segfaults import (CLASS_LABELS, CLASS_ORDER, DELEGATION_SUMMARY_LABELS,
                             DELEGATION_SUMMARY_ORDER, KIND_LABELS, KIND_ORDER, STATUS_LABELS,
                             catalog, delegations_by_signature)
    rows_all, _class_counts = catalog()
    delegated = delegations_by_signature()
    for r in rows_all:
        r['delegation'] = delegated.get(r['key'])
        r['delegation_state'] = (r['delegation'] or {}).get('state') or 'none'
    # The reproduction attempts per row, active and ended, each attempt
    # counted once; a trace-level row carries its members' attempts; and
    # where each signature stands on reproduction (run needed, in
    # progress, not runnable, or settled). Stored data only.
    att = attempts()
    members = {r['key']: [r['key']] + list(r.get('members') or []) for r in rows_all}
    counts = counts_by_signature(att, members)
    states = reproduction_states(rows_all, counts)
    for r in rows_all:
        c = counts.get(r['key']) or {'active': 0, 'ended': 0}
        r['repro_active'], r['repro_ended'] = c['active'], c['ended']
        r['repro_state'] = states.get(r['key'], '')
        r['repro_state_label'] = REPRODUCTION_STATE_LABELS.get(r['repro_state'], r['repro_state'])
    facets = [
        # A segfault or a himem job (SEGFAULT_DIAGNOSIS.md, Memory kills):
        # the first split a reader makes.
        Facet('kind', 'Kind', lambda r: r['kind'],
              display=lambda v: KIND_LABELS.get(v, v), order=KIND_ORDER),
        Facet('class', 'Class', lambda r: r['class'],
              display=lambda v: CLASS_LABELS.get(v, v), order=CLASS_ORDER),
        Facet('exit', 'Exit code', lambda r: str(r['exit_code'])),
        Facet('queue', 'Queue', lambda r: r['site_names'] or None),
        Facet('status', 'Status', lambda r: r['status'],
              display=lambda v: STATUS_LABELS.get(v, v)),
        Facet('reproduction', 'Reproduction', lambda r: r['repro_state'],
              display=lambda v: REPRODUCTION_STATE_LABELS.get(v, v), order=REPRODUCTION_STATE_ORDER),
        Facet('level', 'Level', lambda r: r['level']),
        # Delegated to a person or group outside the operations team
        # (swf-epicprod docs/SEGFAULT_DELEGATION.md), through its finding.
        Facet('delegated', 'Delegated', lambda r: r['delegation_state'],
              display=lambda v: DELEGATION_SUMMARY_LABELS.get(v, v), order=DELEGATION_SUMMARY_ORDER),
    ]
    flt = NarrowingFilter(request.GET, facets)
    # Every row is rendered with its facet values; the browser applies the
    # selection (the server's initial state covers links and no script).
    shown = flt.annotate(rows_all, facets)
    context = {
        'rows': rows_all,
        'shown': shown,
        'total': len(rows_all),
        'crashes_total': sum(r['crashes'] for r in rows_all
                             if r['level'] == 'record' and r['kind'] == 'segfault'),
        'memory_kills_total': sum(r['crashes'] for r in rows_all if r['kind'] == 'himem'),
        'repro_counts': global_counts(att),
        'run_needed': sum(1 for r in rows_all if r['repro_state'] == 'run_needed' and r['level'] == 'record'),
        'narrowing_filter': flt.context(rows_all, facets, request),
    }
    return render(request, 'monitor_app/panda_segfaults.html', context)


def panda_segfault_reproductions(request):
    """Every reproduction attempt of the segfault catalog, one row each,
    execution phase and reproduction result apart, from the signature
    store and the canary store alone (monitor_app/reproductions.py);
    under the narrowing filter, active attempts first. Nothing is
    collected or reconciled on a read."""
    from ..narrowing_filter import Facet, NarrowingFilter
    from ..reproductions import (PHASE_LABELS, PHASE_ORDER, RESULT_LABELS, RESULT_ORDER,
                                 attempts, counts_by_signature, freshness, global_counts,
                                 reproduction_states)
    from ..segfaults import KIND_LABELS, KIND_ORDER
    rows_all = attempts()
    # The signatures that still need a run, for the link to the catalog's
    # run-needed selection (monitor_app/reproductions.py).
    from ..segfaults import catalog
    sig_rows, _counts = catalog()
    members = {r['key']: [r['key']] + list(r.get('members') or []) for r in sig_rows}
    states = reproduction_states(sig_rows, counts_by_signature(rows_all, members))
    run_needed = sum(1 for r in sig_rows if states.get(r['key']) == 'run_needed' and r['level'] == 'record')
    facets = [
        Facet('kind', 'Kind', lambda r: r['kind'],
              display=lambda v: KIND_LABELS.get(v, v), order=KIND_ORDER),
        Facet('phase', 'Execution', lambda r: r['phase'],
              display=lambda v: PHASE_LABELS.get(v, v), order=PHASE_ORDER),
        Facet('result', 'Result', lambda r: r['result'],
              display=lambda v: RESULT_LABELS.get(v, v), order=RESULT_ORDER),
        Facet('queue', 'Queue', lambda r: r['queue'] or None),
        Facet('role', 'Role', lambda r: r['role']),
        # A record-level attempt answers to its own key and to the
        # trace-level signature it is a member of, so the catalog's
        # trace-level row links to its members' attempts.
        Facet('signature', 'Signature',
              lambda r: [r['signature']] + ([r['member_of']] if r.get('member_of') else [])),
    ]
    flt = NarrowingFilter(request.GET, facets)
    shown = flt.annotate(rows_all, facets)
    context = {
        'rows': rows_all,
        'shown': shown,
        'total': len(rows_all),
        'counts': global_counts(rows_all),
        'run_needed': run_needed,
        'freshness': freshness(rows_all),
        'narrowing_filter': flt.context(rows_all, facets, request),
    }
    return render(request, 'monitor_app/panda_segfault_reproductions.html', context)


def panda_segfault_findings(request):
    """Current findings or a saved assessment, joined to the live catalog."""
    from django.http import Http404
    from ..segfaults import findings
    name = request.GET.get('finding')
    version = request.GET.get('version')
    try:
        entries, error = findings(name=name, version=int(version) if version is not None else None,
                                  include_history=True)
    except ValueError:
        raise Http404('No such finding version')
    if name is not None and not entries:
        raise Http404('No such finding')
    from ..authority import may_act
    from ..segfaults import delegate_groups
    user = request.user.username if request.user.is_authenticated else ''
    return render(request, 'monitor_app/panda_segfault_findings.html',
                  {'entries': entries, 'error': error, 'historical': version is not None,
                   'may_delegate': bool(user) and may_act(user) and version is None,
                   'delegate_groups': sorted(delegate_groups()), 'viewer': user})


def panda_segfault_delegate(request, name):
    """Delegate a finding to a person or a delegate group (swf-epicprod
    docs/SEGFAULT_DELEGATION.md): an authenticated operator decision under
    the authority gate. Form fields delegate and ask; JSON out, so it
    works through the swf-remote proxy."""
    from ..segfaults import delegate_finding
    if request.method != 'POST':
        return JsonResponse({'error': 'POST only'}, status=405)
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'sign in to delegate'}, status=403)
    try:
        return JsonResponse(delegate_finding(name, request.POST.get('delegate'),
                                             request.POST.get('ask'), request.user.username))
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)


def panda_segfault_delegation_reply(request, name, delegation_id):
    """The delegate's reply to an open delegation: form fields state
    (accepted, answered, returned) and text; only the delegate or a member
    of the delegated group. JSON out."""
    from ..segfaults import reply_delegation
    if request.method != 'POST':
        return JsonResponse({'error': 'POST only'}, status=405)
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'sign in to reply'}, status=403)
    try:
        return JsonResponse(reply_delegation(name, delegation_id, request.POST.get('state'),
                                             request.POST.get('text'), request.user.username))
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)


def panda_segfault_delegated(request):
    """Delegated to me: the delegations to the signed-in account and to the
    groups that list it, open ones first, each with its finding and a reply
    form (swf-epicprod docs/SEGFAULT_DELEGATION.md). ``?all=1`` lists every
    delegation."""
    from ..segfaults import delegate_groups, delegations, findings
    user = request.user.username if request.user.is_authenticated else ''
    show_all = request.GET.get('all') == '1'
    rows = delegations(person=None if show_all else (user or '-'))
    groups = delegate_groups()
    mine = {g for g, v in groups.items() if user and (user in v['conveners'] or user in v['members'])}
    entries = {e['name']: e for e in findings()[0]} if rows else {}
    for r in rows:
        e = entries.get(r['finding']) or {}
        r.update(anchor=e.get('anchor', ''), crashes=e.get('crashes'), rows_lost=e.get('rows_lost'),
                 events_lost=e.get('events_lost'), signatures=[s.get('key') for s in e.get('signatures') or []],
                 may_reply=bool(user) and r.get('state') in ('delegated', 'accepted')
                 and (r.get('delegate') == user or r.get('delegate') in mine))
    return render(request, 'monitor_app/panda_segfault_delegated.html',
                  {'rows': rows, 'viewer': user, 'my_groups': sorted(mine), 'show_all': show_all})


def panda_segfault_detail(request, key):
    """One crash signature: its tasks, configuration, sites, crashed jobs,
    trace, reproductions, verdict and assessments."""
    from django.http import Http404
    from django.shortcuts import redirect
    from ..models import CrashSignature
    from ..segfaults import signature_detail
    detail = signature_detail(key)
    if detail is None:
        # A retired plain key of a task whose crashes split by stage: the
        # link lands on the largest stage entry, whose page lists the rest.
        stage_entry = (CrashSignature.objects.filter(key__startswith=f'{key}:')
                       .order_by('-crashes', 'key').first()) if key.count(':') == 1 else None
        if stage_entry is not None:
            return redirect('monitor_app:panda_segfault_detail', key=stage_entry.key)
        raise Http404(f'no crash signature {key}')
    return render(request, 'monitor_app/panda_segfault_detail.html',
                  {'sig': detail})


def panda_segfault_dig(request, key):
    """The Dig action: queue one signature's trace fetch to the production
    operations agent (SEGFAULT_DIAGNOSIS.md, The dig); the result reaches
    the page as segfault_dig_done over the SSE relay. An authenticated
    operator decision under the authority gate; JSON in and out."""
    from ..models import CrashSignature
    if request.method != 'POST':
        return JsonResponse({'error': 'POST only'}, status=405)
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'sign in to dig'}, status=403)
    sig = CrashSignature.objects.filter(key=key).only('key').first()
    if sig is None:
        return JsonResponse({'error': f'no crash signature {key}'}, status=404)
    pandaid = (request.POST.get('pandaid') or '').strip()
    if pandaid and not pandaid.isdigit():
        return JsonResponse({'error': 'pandaid must be a number'}, status=400)
    msg = {'msg_type': 'segfault_dig', 'namespace': 'prodops', 'key': key,
           'requested_by': request.user.username}
    if pandaid:
        msg['pandaid'] = pandaid
    try:
        queued = ActiveMQConnectionManager().send_message(
            '/queue/epicprod.ops', json.dumps(msg))
    except Exception as e:
        logger.error(f"segfault dig trigger failed for {key}: {e}")
        queued = False
    if not queued:
        return JsonResponse({'error': 'the ops-agent queue could not be reached'},
                            status=502)
    log_epicprod_action('web', 'segfault_dig_request', subject_type='crash_signature',
                        subject_key=key, username=request.user.username,
                        sublevel='low', live_default=False, pandaid=pandaid or None)
    return JsonResponse({'queued': True, 'key': key, 'pandaid': pandaid or None})


def panda_segfault_reproduce(request, key):
    """The Reproduce action: run the crashed job's row again as payload
    canaries on the production queue and the reference queue
    (SEGFAULT_DIAGNOSIS.md, Reproduction), queued to the canary agent;
    the outcomes are read from the runs on the next visit. JSON in and
    out; authenticated, under the authority gate."""
    from ..models import CrashSignature
    from ..segfaults import REFERENCE_QUEUE, reproduce, reproduction_plan
    if request.method == 'GET':
        # The plan a page shows before asking: the job, its row, the queues
        # and the production queue's memory.
        sig = CrashSignature.objects.filter(key=key).first()
        if sig is None:
            return JsonResponse({'error': f'no crash signature {key}'}, status=404)
        pandaid = (request.GET.get('pandaid') or '').strip()
        try:
            plan = reproduction_plan(sig, int(pandaid) if pandaid.isdigit() else None)
        except ValueError as e:
            return JsonResponse({'error': str(e)}, status=400)
        return JsonResponse(plan)
    if request.method != 'POST':
        return JsonResponse({'error': 'GET or POST'}, status=405)
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'sign in to reproduce'}, status=403)
    sig = CrashSignature.objects.filter(key=key).first()
    if sig is None:
        return JsonResponse({'error': f'no crash signature {key}'}, status=404)
    pandaid = (request.POST.get('pandaid') or '').strip()
    queues = [q.strip() for q in request.POST.getlist('queue') if q.strip()]
    if not queues:
        return JsonResponse({'error': 'name at least one queue'}, status=400)
    mem_limits = {}
    for q in queues:
        raw = (request.POST.get(f'mem_limit_mb[{q}]') or '').strip()
        if raw:
            if not raw.isdigit():
                return JsonResponse({'error': f'memory limit for {q} must be MB'}, status=400)
            mem_limits[q] = int(raw)
    try:
        entries = reproduce(sig, int(pandaid) if pandaid.isdigit() else None,
                            queues, mem_limits, request.user.username)
    except ValueError as e:
        return JsonResponse({'error': str(e)}, status=400)
    except RuntimeError as e:
        logger.error(f"segfault reproduce {key}: {e}")
        return JsonResponse({'error': str(e)}, status=502)
    log_epicprod_action('web', 'segfault_reproduce', subject_type='crash_signature',
                        subject_key=key, username=request.user.username,
                        sublevel='normal', live_default=False,
                        message=(f"segfault_reproduce {key}: job {entries[0]['pandaid']} "
                                 f"on {', '.join(queues)}"),
                        runs=len(entries))
    return JsonResponse({'queued': True, 'key': key, 'runs': entries,
                         'reference_queue': REFERENCE_QUEUE})


def panda_segfault_package(request, key):
    """The reproduction package: POST queues its build for a crashed job to
    the production operations agent (segfault_package_done when built);
    GET serves the built tarball from the package store."""
    from ..models import CrashSignature
    sig = CrashSignature.objects.filter(key=key).first()
    if sig is None:
        return JsonResponse({'error': f'no crash signature {key}'}, status=404)
    if request.method == 'GET':
        tarball = (sig.package or {}).get('tarball') or ''
        root = os.path.join(os.environ.get('SWF_TMP_DIR', '/data/swf-tmp'), 'segfault-packages')
        if not tarball or not os.path.realpath(tarball).startswith(os.path.realpath(root) + os.sep) \
                or not os.path.isfile(tarball):
            return HttpResponse('no package built for this signature\n', status=404,
                                content_type='text/plain; charset=utf-8')
        from django.http import FileResponse
        return FileResponse(open(tarball, 'rb'), as_attachment=True,
                            filename=os.path.basename(tarball),
                            content_type='application/gzip')
    if request.method != 'POST':
        return JsonResponse({'error': 'GET or POST'}, status=405)
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'sign in to build a package'}, status=403)
    pandaid = (request.POST.get('pandaid') or '').strip()
    if not pandaid.isdigit():
        from ..segfaults import representative
        rep = representative(sig)
        if rep is None:
            return JsonResponse({'error': 'no crashed job on record'}, status=400)
        pandaid = str(rep[0])
    msg = {'msg_type': 'segfault_package', 'namespace': 'prodops', 'key': key,
           'pandaid': pandaid, 'requested_by': request.user.username}
    try:
        queued = ActiveMQConnectionManager().send_message('/queue/epicprod.ops', json.dumps(msg))
    except Exception as e:
        logger.error(f"segfault package trigger failed for {key}: {e}")
        queued = False
    if not queued:
        return JsonResponse({'error': 'the ops-agent queue could not be reached'}, status=502)
    return JsonResponse({'queued': True, 'key': key, 'pandaid': int(pandaid)})


def panda_segfault_diagnose(request, key):
    """The Diagnose action: queue the signature's LLM study to the
    production operations agent (SEGFAULT_DIAGNOSIS.md, Diagnosis); the
    page hears segfault_diagnose_queued when the run is submitted and
    segfault_diagnosis_done when the result is enforced."""
    from ..models import CrashSignature
    if request.method != 'POST':
        return JsonResponse({'error': 'POST only'}, status=405)
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'sign in to diagnose'}, status=403)
    sig = CrashSignature.objects.filter(key=key).first()
    if sig is None:
        return JsonResponse({'error': f'no crash signature {key}'}, status=404)
    msg = {'msg_type': 'segfault_diagnose', 'namespace': 'prodops', 'key': key,
           'requested_by': request.user.username}
    try:
        queued = ActiveMQConnectionManager().send_message('/queue/epicprod.ops', json.dumps(msg))
    except Exception as e:
        logger.error(f"segfault diagnose trigger failed for {key}: {e}")
        queued = False
    if not queued:
        return JsonResponse({'error': 'the ops-agent queue could not be reached'}, status=502)
    log_epicprod_action('web', 'segfault_diagnose_request', subject_type='crash_signature',
                        subject_key=key, username=request.user.username,
                        sublevel='low', live_default=False)
    return JsonResponse({'queued': True, 'key': key})


# The tasks an error row names its input samples for, most failures first.
ERROR_SAMPLE_TASKS = 3


def _task_samples(taskids):
    """Each JEDI task's input sample as PCS records it, below ``/EVGEN/``:
    ``{40856: 'DIS/BeAGLE1.03.02-3.1/eAu/9x100/q2_10to100'}``, the first
    of its paths with the count of any others. An internal-EVGEN task
    names the sample its jobs generate; a task PCS does not know is left
    out. Local reads only (ProdTask.evgen_paths, with the tag scan done
    once for the page)."""
    taskids = {int(t) for t in taskids if t}
    if not taskids:
        return {}
    try:
        from pcs.commands import internal_evgen_sample
        from pcs.models import (PandaTasks, evgen_paths_by_tags, evgen_paths_for,
                                evgen_paths_for_tags)
    except ImportError:
        return {}
    out, by_tags = {}, None
    for link in (PandaTasks.objects.filter(jedi_task_id__in=taskids)
                 .select_related('prod_task__dataset', 'prod_task__prod_config')):
        task = link.prod_task
        try:
            paths = evgen_paths_for(task.inputs, task.input_source_location)
            if not paths and task.dataset_id:
                cfg = task.get_effective_config()
                if str((cfg.get('data') or {}).get('workflow_mode') or '') == 'internal_evgen':
                    paths = [internal_evgen_sample(task)[0]]
                else:
                    if by_tags is None:
                        by_tags = evgen_paths_by_tags()
                    paths = evgen_paths_for_tags(task.dataset, by_tags)
        except Exception:  # noqa: BLE001 - a sample name is a courtesy, never a failure
            logger.warning('error summary: no sample for task %s', link.jedi_task_id, exc_info=True)
            continue
        if paths:
            first = str(paths[0])
            first = first[len('/EVGEN/'):] if first.startswith('/EVGEN/') else first.lstrip('/')
            out[link.jedi_task_id] = first + (f' (+{len(paths) - 1})' if len(paths) > 1 else '')
    return out


def _error_samples_html(task_counts, samples):
    """The muted line under an error row naming its tasks' samples:
    ``Input: 40856 DIS/BeAGLE1.03.02-3.1/eAu/9x100/q2_10to100``, each task
    linked, at most ERROR_SAMPLE_TASKS of them."""
    parts = []
    for tc in task_counts[:ERROR_SAMPLE_TASKS]:
        taskid = tc.get('taskid')
        if not taskid:
            continue
        url = reverse('monitor_app:panda_task_detail', kwargs={'jeditaskid': taskid})
        sample = samples.get(int(taskid))
        parts.append(f'<a href="{url}">{taskid}</a>' + (f' {escape(sample)}' if sample else ''))
    if not parts:
        return ''
    more = len(task_counts) - ERROR_SAMPLE_TASKS
    tail = f' (+{more} more)' if more > 0 else ''
    return f'<div class="text-muted small">Input: {"; ".join(parts)}{tail}</div>'


def panda_errors_datatable_ajax(request):
    from ..cached_product import get_product

    dt = DataTablesProcessor(request, [c['name'] for c in ERROR_COLUMNS],
                             default_order_column=3, default_order_direction='desc')
    days = _get_jobs_days(request)
    ended_after, ended_before = _get_ended_window(request)
    username = request.GET.get('username', '') or None
    site = request.GET.get('site', '') or None
    execsite = request.GET.get('execsite', '') or None
    error_source = request.GET.get('error_source', '') or None
    # Terminal-state filter, one status or CSV. The default excludes
    # closed: the server disposed of those jobs for workflow reasons,
    # by design not actual errors — the closed population stays
    # visible in the status chips' counts and is one click away.
    status = request.GET.get('status', '') or 'failed,cancelled'
    classified = request.GET.get('classified') == '1'
    taskid = request.GET.get('taskid', '') or None

    # Served as a cached product: the error aggregation scans the window's
    # full faulty-job population (multi-second under failure churn), so
    # requests serve the stored summary and rebuilds run behind them.
    product = get_product(
        f'panda_errors:v8:{days}:{username or ""}:{site or ""}:{execsite or ""}'
        f':{error_source or ""}:{status or ""}:{int(classified)}:'
        f'{taskid or ""}:'
        f'{ended_after.isoformat() if ended_after else ""}:'
        f'{ended_before.isoformat() if ended_before else ""}',
        lambda: error_summary(days=days, username=username, site=site, execsite=execsite,
                              error_source=error_source, limit=200,
                              taskid=taskid,
                              ended_after=ended_after,
                              ended_before=ended_before, status=status,
                              classified=classified),
        ttl_seconds=300,
        refresh=request.GET.get('refresh') == '1',
    )
    result = product['value'] or {}
    product_extra = {
        'product_built_at': (product['built_at'].isoformat()
                             if product['built_at'] else None),
        'product_age_seconds': product['age_seconds'],
        'product_refreshing': product['refreshing'],
        # Chip basis: per-status totals of the unrestricted window
        # population, and the selection this response was built under.
        'status_counts': result.get('status_counts') or {},
        'status_selected': status,
        'task_counts': result.get('task_counts') or [],
        # The failures under a declared downtime, per declaration.
        'declared': result.get('declared'),
    }

    if 'error' in result:
        return dt.create_response([], 0, 0, extra=product_extra)

    errors = result.get('errors', [])
    # A newly fetched representative log can explain a stored pattern
    # immediately, without rescanning the job population.
    from ..error_corrections import apply_to_summary
    apply_to_summary(errors)
    total = len(errors)
    samples = _task_samples(tc['taskid'] for err in errors
                            for tc in (err.get('task_counts') or [])[:ERROR_SAMPLE_TASKS])

    data = []
    for err in errors:
        diag_params = {key: value for key, value in request.GET.items()
                       if key in ('site', 'execsite', 'taskid', 'status', 'hours',
                                  'ended_after', 'ended_before')}
        diag_params.update(days=days, error_source=err['error_source'], error_code=err['error_code'])
        diag_url = reverse('monitor_app:panda_diagnostics_list') + '?' + urlencode(diag_params)
        users_str = ', '.join(err.get('users', [])[:5])
        if len(err.get('users', [])) > 5:
            users_str += f' (+{len(err["users"]) - 5})'
        sites_str = ', '.join(err.get('sites', [])[:3])
        if len(err.get('sites', [])) > 3:
            sites_str += f' (+{len(err["sites"]) - 3})'

        # Plain escaped text: the cell's CSS ellipsis truncates visually
        # and the base template titles the td with the full value, which
        # Bootstrap shows as the one immediate tooltip. An inner
        # title= span would add a second, delayed native floater.
        diag_text = escape(err.get('error_diag', '') or '')
        witness = err.get('payload_evidence')
        if witness:
            witness_url = reverse('monitor_app:panda_job_detail', args=[witness['pandaid']])
            diag_text = (f'{escape(witness["summary"])} '
                         f'(<a href="{witness_url}">sample {witness["pandaid"]}</a>)'
                         f'<div class="text-muted small">Reported: {diag_text}</div>')
        # The correction root: a label a rule marks unreliable renders
        # its corrected reading first, the reported text beneath it.
        # Average run time before this error ended the job; patterns
        # whose jobs never started (pre-run failures) say so instead of
        # averaging in zeros.
        avg_text = _duration_text(err.get('avg_seconds_to_error'))
        never_started = err.get('never_started_count') or 0
        if not avg_text and never_started:
            avg_text = 'never started'
        elif avg_text and never_started:
            avg_text += f' ({never_started} never started)'

        # A pattern whose label a rule marks unreliable presents as its
        # real failure modes: one row per mode, each with its count.
        corr = err.get('correction')
        modes = (corr.get('modes') or []) if corr else []
        if corr and not modes:
            modes = [{'reading': corr['label'],
                      'count': err.get('count', 0)}]
        if witness:
            rows_out = [(diag_text, str(err.get('count', 0)))]
        elif modes:
            rows_out = [(escape(m['reading']), str(m['count']))
                        for m in modes]
        else:
            rows_out = [(diag_text, str(err.get('count', 0)))]
        # What the failing jobs ran on: each task's input sample, so the
        # row names the generator and sample, not only a task number.
        sample_html = _error_samples_html(err.get('task_counts') or [], samples)
        if sample_html:
            rows_out = [(text + sample_html, count) for text, count in rows_out]
        for cell_text, cell_count in rows_out:
            data.append([
                f'<a href="{diag_url}">{err["error_source"]}</a>',
                str(err.get('error_code', '')),
                cell_text,
                cell_count,
                str(err.get('task_count', 0)),
                avg_text,
                users_str,
                sites_str,
            ])

    return dt.create_response(data, total, total, extra=product_extra)


# ── Diagnostics ──────────────────────────────────────────────────────────────

def panda_diagnostics_list(request):
    days = _get_jobs_days(request)
    context = {
        'table_title': 'PanDA Job Diagnostics',
        'table_description': 'Up to 500 newest jobs matching the selected failure window and filters.',
        'diagnostic_filters': {key: request.GET.get(key, '') for key in
            ('username', 'site', 'taskid', 'execsite', 'status', 'error_source',
             'error_code', 'ended_after', 'ended_before')},
        'ajax_url': reverse('monitor_app:panda_diagnostics_datatable_ajax'),
        'columns': DIAG_COLUMNS,
    }
    context.update(_days_context(days))
    return render(request, 'monitor_app/panda_diagnostics.html', context)


def panda_diagnostics_datatable_ajax(request):
    dt = DataTablesProcessor(request, [c['name'] for c in DIAG_COLUMNS],
                             default_order_column=0, default_order_direction='desc')
    days = _get_jobs_days(request)
    username = request.GET.get('username', '') or None
    site = request.GET.get('site', '') or None
    taskid = request.GET.get('taskid', '') or None
    error_source = request.GET.get('error_source', '') or None

    ended_after, ended_before = _get_ended_window(request)
    result = diagnose_jobs(days=days, username=username, site=site,
                           taskid=taskid, error_component=error_source,
                           limit=500, execsite=request.GET.get('execsite') or None,
                           ended_after=ended_after, ended_before=ended_before,
                           status=request.GET.get('status') or None,
                           error_code=request.GET.get('error_code'))

    if 'error' in result:
        return dt.create_response([], 0, 0)

    jobs = result.get('jobs', [])
    total = len(jobs)

    # Apply pagination
    page_jobs = jobs[dt.start:dt.start + dt.length]

    data = []
    for job in page_jobs:
        job_url = reverse('monitor_app:panda_job_detail', args=[job['pandaid']])
        task_url = reverse('monitor_app:panda_task_detail', args=[job['jeditaskid']]) if job.get('jeditaskid') else None

        errors_html = []
        for err in job.get('errors', []):
            corr = err.get('correction')
            diag = corr['label'] if corr else err.get('diag', '')
            if len(diag) > 80:
                diag = diag[:77] + '...'
            errors_html.append(f'<strong>{err["component"]}</strong>:{err["code"]} {diag}')
        declared = (job.get('errors') or [{}])[0].get('declared') if job.get('errors') else None
        if declared:
            # The declaration leads: the job ended under a declared
            # downtime of its queue (or the cache lag after it).
            errors_html.insert(0, f'<span class="offline_fill px-1">declared downtime: {escape(declared["line"])}</span>')

        data.append([
            f'<a href="{job_url}">{job["pandaid"]}</a>',
            f'<a href="{task_url}">{job["jeditaskid"]}</a>' if task_url else str(job.get('jeditaskid', '')),
            job.get('produsername', ''),
            _fill_cell(job['jobstatus'], job['jobstatus']) if job.get('jobstatus') else '',
            job.get('computingsite', ''),
            '<br>'.join(errors_html) if errors_html else '',
            _fmt_dt(job.get('endtime')),
        ])

    return dt.create_response(data, total, total)


# ── ePIC Queue views ────────────────────────────────────────────────────────

SPARK_SPAN_DAYS = 14
SPARK_BIN_HOURS = 8


def _queue_completion_sparklines():
    """Per-queue finished/failed completion flows for the 2-week
    thumbnail sparklines: per-4-hour-bin deltas of the per-site
    cumulative finished and failed counters in epicprod panda snaps,
    extracted server-side (jsonb path, no full-state parsing).

    A bin with no snaps is a coverage gap (None); the next sampled bin
    carries the delta accumulated across the gap. A counter reset
    (negative delta) renders as a gap, never as a negative flow.
    """
    from django.db import connection
    from django.utils import timezone as dj_timezone
    now = dj_timezone.now()
    nbins = SPARK_SPAN_DAYS * 24 // SPARK_BIN_HOURS
    # One extra lead-in bin supplies the baseline for the first delta.
    start = now - timedelta(days=SPARK_SPAN_DAYS, hours=SPARK_BIN_HOURS)
    sql = """
        SELECT snap_time, state#>'{components,panda,data,jobs,sites}'
        FROM snapper_system_snap
        WHERE scope = 'epicprod'
          AND snap_time >= %s
          AND changed_components @> %s::jsonb
          AND state#>'{components,panda,data,jobs,sites}' IS NOT NULL
        ORDER BY snap_time
    """
    with connection.cursor() as cursor:
        cursor.execute(sql, [start, '["panda"]'])
        rows = cursor.fetchall()
    if not rows:
        return {}
    counters = {}              # site -> {slot: (cum finished, cum failed)}
    for snap_time, sites in rows:
        if isinstance(sites, str):
            try:
                sites = json.loads(sites)
            except ValueError as e:
                logger.error("sparkline snap JSON parse failed: %s", e)
                continue
        age_h = (now - snap_time).total_seconds() / 3600.0
        slot = nbins - 1 - int(age_h // SPARK_BIN_HOURS)
        if slot < -1:
            continue
        for site, block in (sites or {}).items():
            cum = (block or {}).get('cum') or {}
            counters.setdefault(site, {})[slot] = (
                cum.get('finished') or 0, cum.get('failed') or 0)
    sites_out = {}
    for site, per_slot in counters.items():
        flows = []
        prev = per_slot.get(-1)
        for i in range(nbins):
            cur = per_slot.get(i)
            if cur is None or prev is None:
                flows.append(None)
            else:
                dfin, dfail = cur[0] - prev[0], cur[1] - prev[1]
                flows.append([dfin, dfail]
                             if dfin >= 0 and dfail >= 0 else None)
            if cur is not None:
                prev = cur
        sites_out[site] = flows
    return {'nbins': nbins, 'sites': sites_out}


def _spark_svg(series, width=120, height=40):
    """Stacked-area sparkline geometry for one queue's completion flows:
    green fill = finished, red band above it = failed, scaled to the
    queue's own peak total. None bins are coverage gaps and break the
    paths."""
    if not series:
        return None
    totals = [(v[0] + v[1]) if v is not None else None for v in series]
    peak = max((t for t in totals if t is not None), default=None)
    if peak is None:
        return None
    scale = peak if peak > 0 else 1
    n = len(series)
    step = width / max(n - 1, 1)
    top, base = 2.0, float(height)
    span = base - top
    green, red = [], []
    seg = []                   # (x, y at finished, y at finished+failed)

    def close_segment():
        if not seg:
            return
        fin_fwd = ' L '.join(f'{x:.1f},{yf:.1f}' for x, yf, yt in seg)
        green.append(
            f'M {seg[0][0]:.1f},{base:.1f} L {fin_fwd} '
            f'L {seg[-1][0]:.1f},{base:.1f} Z')
        if any(yt < yf for x, yf, yt in seg):
            tot_fwd = ' L '.join(f'{x:.1f},{yt:.1f}' for x, yf, yt in seg)
            fin_back = ' L '.join(
                f'{x:.1f},{yf:.1f}' for x, yf, yt in reversed(seg))
            red.append(f'M {tot_fwd} L {fin_back} Z')

    for i, v in enumerate(series):
        if v is None:
            close_segment()
            seg = []
            continue
        dfin, dfail = v
        y_fin = base - span * dfin / scale
        y_tot = base - span * (dfin + dfail) / scale
        seg.append((i * step, y_fin, y_tot))
    close_segment()
    if not green:
        return None
    fin_total = sum(v[0] for v in series if v is not None)
    fail_total = sum(v[1] for v in series if v is not None)
    return {
        'w': width, 'h': height,
        'green': ' '.join(green), 'red': ' '.join(red),
        'fin_total': fin_total, 'fail_total': fail_total,
        'total': fin_total + fail_total,
    }


def _landing_declines_product():
    """Landing declines per queue over the standing 2-week window, from
    the payload's decline exit code on the PanDA record (swf-epicprod
    docs/EPICPROD_PAYLOAD.md, exit code 80): a worker that could not
    reach the Rucio server or the input door and started no work. A
    cached product, since the query scans two weeks of jobs; 15 minutes
    is fresh enough for a count that a job page can always confirm."""
    from ..cached_product import get_product
    product = get_product(
        'epic_queues_landing_declines:v1',
        lambda: landing_declines(SPARK_SPAN_DAYS),
        ttl_seconds=15 * 60, async_first_fill=True)
    value = (product or {}).get('value') or {}
    if 'error' in value:
        logger.error('landing declines product carries an error: %s',
                     value['error'])
        return {}
    return value


def _node_declines_product():
    """Landing declines per worker node over the same standing window, from
    the job record joined to the payload reports the sweep files. Cached
    like the per-queue product: the query scans two weeks of jobs and reads
    the filed reports, and a count is never the thing a decision turns on
    within fifteen minutes."""
    from ..cached_product import get_product
    product = get_product(
        'epic_queues_node_declines:v1',
        lambda: node_declines(SPARK_SPAN_DAYS),
        ttl_seconds=15 * 60, async_first_fill=True)
    value = (product or {}).get('value') or {}
    if value.get('error'):
        logger.error('node declines product carries an error: %s',
                     value['error'])
        return []
    return [row for row in value.get('nodes') or []
            if row.get('site') not in settings.CANARY_CLOSED_QUEUES]


def _exclusions_context():
    """What the OSG submission excludes, reported if possible.

    The submit host reports what it is actually enforcing
    (docs/OSG_SUBMIT_REPORTER.md); the declared list in
    ``swf_epicprod.osg_exclusions`` carries the measurement that put each
    entry there. The reported list is the authority for *what* is
    excluded and the declared list supplies *why*, joined by site and
    node. An entry the host enforces that we hold no evidence for
    therefore shows with its evidence blank, which is worth seeing: it
    means someone excluded something without a record of the reason.

    With no report the declared list stands alone and the page says so,
    because a copy presented as live is the failure this exists to end.
    """
    from swf_epicprod import osg_exclusions
    from ..host_reports import latest

    context = {
        'exclusion_as_of': osg_exclusions.AS_OF,
        'exclusion_queues': ', '.join(q for q in osg_exclusions.QUEUES
                                    if q not in settings.CANARY_CLOSED_QUEUES),
        'exclusion_totals': osg_exclusions.totals(),
    }
    report = latest('osgsub01') or {}
    live = ((report.get('record') or {}).get('exclusions') or {})

    if live.get('sites') is None:
        context.update({
            'excluded_sites': osg_exclusions.EXCLUDED_SITES,
            'excluded_nodes': osg_exclusions.EXCLUDED_SITE_NODES,
            'exclusion_source': 'declared',
        })
        return context

    by_site = {s['site']: s for s in osg_exclusions.EXCLUDED_SITES}
    by_node = {(n['site'], n['node'].split('.')[0]): n
               for n in osg_exclusions.EXCLUDED_SITE_NODES}

    sites = []
    for name in live['sites']:
        row = dict(by_site.get(name) or {})
        row['site'] = name
        sites.append(row)

    nodes = []
    for pair in live.get('site_nodes') or []:
        known = by_node.get((pair['site'], pair['node']))
        row = dict(known or {})
        row['site'] = pair['site']
        # The clause carries the host's first label; show the full name
        # where the record has one, since that is what an operator reads.
        row['node'] = (known or {}).get('node') or pair['node']
        nodes.append(row)

    context.update({
        'excluded_sites': sites,
        'excluded_nodes': nodes,
        'exclusion_source': 'reported',
        'exclusion_reported_at': report.get('reported_at'),
        'exclusion_age_seconds': report.get('age_seconds'),
        'exclusion_file_modified': live.get('modified'),
        'exclusion_queues': ', '.join(q for q in (live.get('queues')
                                      or osg_exclusions.QUEUES)
                                    if q not in settings.CANARY_CLOSED_QUEUES),
        'exclusion_pool': (report.get('record') or {}).get('pool') or {},
    })
    return context


def _reported_submission(queue_name):
    """How one queue's pilots are submitted, as the submit host reports it.

    Only the queues the submit host serves have this; everything else
    returns None and the page shows nothing rather than an empty card.
    The facts are the ones that decide where a pilot may land and what
    it asks for, which live in the submit description and the harvester
    queue configuration and are invisible from here
    (docs/OSG_SUBMIT_REPORTER.md).
    """
    from ..host_reports import latest
    report = latest('osgsub01') or {}
    record = report.get('record') or {}
    queues = record.get('queues') or {}
    entry = queues.get(queue_name)
    if not isinstance(entry, dict):
        return None
    sdf_name = entry.get('submit_description')
    sdf = (record.get('submit_descriptions') or {}).get(sdf_name) or {}
    return {
        'reported_at': report.get('reported_at'),
        'submit_description': sdf_name,
        'modified': sdf.get('modified'),
        'requirements': sdf.get('requirements'),
        'executable': sdf.get('executable'),
        'job_duration_category': sdf.get('job_duration_category'),
        'request_cpus': sdf.get('request_cpus'),
        'request_memory': sdf.get('request_memory'),
        'request_disk': sdf.get('request_disk'),
        'max_workers': entry.get('max_workers'),
        'max_new_workers_per_cycle': entry.get('max_new_workers_per_cycle'),
        'workflow': entry.get('workflow'),
        'excluded_sites': sdf.get('excluded_sites') or [],
        'excluded_site_nodes': sdf.get('excluded_site_nodes') or [],
        'pool': record.get('pool') or {},
        'schedd': record.get('schedd') or {},
    }


from ..host_reports import HARVESTER_HOSTS  # noqa: E402


def _utc_eastern(value):
    """A record's UTC time (ISO, or 'YYYY-MM-DD HH:MM:SS') in Eastern Time;
    the value unchanged when it does not read as a time."""
    try:
        at = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return value
    if at.tzinfo is None:
        at = at.replace(tzinfo=dt_timezone.utc)
    return at.astimezone(_EASTERN).strftime('%Y-%m-%d %H:%M ET')


def _names_queue(message, queue):
    return re.search(r'(?<!\w)' + re.escape(queue) + r'(?!\w)', message or '') is not None


def _dialogs_for_queue(dialogs, queue_name, queues):
    """The record's harvester dialogs as one queue's page shows them, times
    in Eastern Time (the record keeps UTC, as every host record does): each
    kind of message that names this queue or none of the harvester's
    queues. A kind naming only another of its queues is not shown, so an
    error on a queue the harvester also serves does not read as this
    queue's. A record from before the kinds (reporter 1.0) shows its
    modules' latest messages."""
    if not isinstance(dialogs, dict):
        return {}
    if not isinstance(dialogs.get('messages'), list):
        if not isinstance(dialogs.get('modules'), dict):
            return {}
        return {'hours': dialogs.get('hours'),
                'messages': [dict(d or {}, module=module, first_at=None,
                                  last=dict((d or {}).get('last') or {},
                                            at=_utc_eastern(((d or {}).get('last') or {}).get('at'))))
                             for module, d in dialogs['modules'].items()]}
    others = [q for q in queues if q != queue_name]
    shown = []
    for k in dialogs['messages']:
        if not isinstance(k, dict):
            continue
        message = (k.get('last') or {}).get('message')
        if not _names_queue(message, queue_name) and any(_names_queue(message, q) for q in others):
            continue
        shown.append(dict(k, first_at=_utc_eastern(k.get('first_at')),
                          last=dict(k.get('last') or {}, at=_utc_eastern((k.get('last') or {}).get('at')))))
    return {'hours': dialogs.get('hours'), 'messages': shown,
            'messages_dropped': dialogs.get('messages_dropped')}


def _reported_harvester(queue_name):
    """How one queue gets work, as its harvester host reports it: the last
    job fetch and its outcome, the interval's fetches and workers, and the
    failed calls to the PanDA server (docs/HARVESTER_REPORTER.md).

    None for a queue no reporting harvester serves, so the page shows
    nothing rather than an empty card."""
    from ..host_reports import latest
    for host in HARVESTER_HOSTS:
        report = latest(host) or {}
        record = report.get('record') or {}
        fetch = ((record.get('fetching') or {}).get('queues') or {}).get(queue_name)
        submit = ((record.get('submission') or {}).get('queues') or {}).get(queue_name)
        db = record.get('harvester_db') or {}
        limits = next((q for q in (db.get('launch_limits') or [])
                       if isinstance(q, dict) and q.get('queue') == queue_name), None)
        not_finished = db.get('not_finished') or {}
        nf_site = (not_finished.get('sites') or {}).get(queue_name)
        if not isinstance(fetch, dict) and not isinstance(submit, dict) and limits is None:
            continue
        calls = record.get('failed_calls') or {}
        return {
            'host': host,
            'reported_at': report.get('reported_at'),
            'age_seconds': report.get('age_seconds'),
            'interval_seconds': (record.get('interval') or {}).get('seconds'),
            'fetch': fetch or {},
            'submit': submit or {},
            # a source the record could not read (the Perlmutter record has
            # no harvester logs): the page says so instead of reading zero
            'fetch_error': (record.get('fetching') or {}).get('error'),
            'submit_error': (record.get('submission') or {}).get('error'),
            'dialogs': _dialogs_for_queue(
                record.get('dialogs'), queue_name,
                [q.get('queue') for q in (db.get('launch_limits') or [])
                 if isinstance(q, dict) and q.get('queue')]),
            'failed_calls': {d: v for d, v in calls.items()
                             if isinstance(v, dict) and v.get('failed')},
            # From the harvester's database and condor logs (reporter 1.1).
            'limits': limits,
            'workers_now': (db.get('workers_now') or {}).get(queue_name)
                           if isinstance(db.get('workers_now'), dict) else None,
            'ended': ((db.get('workers_ended') or {}).get('sites') or {}).get(queue_name),
            'not_finished': dict(nf_site, reasons=[
                dict(r, last_ended=_utc_eastern(r.get('last_ended'))) if isinstance(r, dict) else r
                for r in (nf_site.get('reasons') or [])]) if isinstance(nf_site, dict) else nf_site,
            'admission_declines': db.get('admission_declines')
                                  if queue_name == 'BNL_OSG_PanDA_1' else None,
            'not_finished_hours': not_finished.get('hours'),
            'db_error': db.get('error'),
        }
    return None


def _batch_knowledge():
    """The batch-record knowledge base as the learning pass last built it.

    A file read of a product the nightly pass writes, so the page costs
    nothing and shows exactly what the corpus said when it was last mined
    (docs/ERROR_ATTRIBUTION.md, Retention and learning)."""
    from monitor_app import batch_records
    return batch_records.knowledge() or {}


def epic_queues_list(request):
    """ePIC compute queues from live PanDA schedconfig."""
    result = list_queues(vo='eic')
    queues = result.get('queues', [])
    # Operator-written description and tier live in the local model's
    # metadata, which the CRIC sync never touches. One query, attached by
    # name. The tier held there overrides schedconfig, whose value reflects
    # the parent site rather than the facility actually providing the cycles.
    from monitor_app.models import PandaQueue
    local = {
        row.queue_name: (row.metadata or {})
        for row in PandaQueue.objects.only('queue_name', 'metadata')
    }
    # Canary's curated per-queue health, the failure percentage its policy
    # judges, and the last job activity from the PanDA jobs tables, all
    # joined by queue name.
    from canary.store.models import PassiveSample, Queue as CanaryQueue
    canary_queues = list(CanaryQueue.objects.all())
    canary_health = {q.name: q.status for q in canary_queues}
    canary_names = {q.id: q.name for q in canary_queues}
    canary_pct = {}
    canary_njobs = {}
    seen_samples = set()
    for sample in PassiveSample.objects.order_by('queue_id', '-window_end'):
        if sample.queue_id in seen_samples:
            continue
        seen_samples.add(sample.queue_id)
        name = canary_names.get(sample.queue_id)
        if not name:
            continue
        canary_njobs[name] = sample.njobs
        if sample.failure_rate is not None:
            canary_pct[name] = f'{sample.failure_rate * 100:.0f}%'
    last_use = queue_last_use()
    pools = readings_by_queue([q.get('panda_queue') for q in queues])
    from ..cached_product import get_product
    spark_product = get_product(
        'epic_queues_sparklines:v3', _queue_completion_sparklines,
        ttl_seconds=6 * 3600, async_first_fill=True)
    spark_data = (spark_product or {}).get('value') or {}
    spark_sites = spark_data.get('sites') or {}
    declines = _landing_declines_product()
    # What CRIC declares for the queue: the rule in force or the next
    # window, from the declared record (CONTINUOUS_PRODUCTION.md,
    # Declared downtime); one read for the page.
    from ..declared import declared_for
    declared = declared_for('queue')
    for queue in queues:
        name = queue.get('panda_queue')
        meta = local.get(name, {})
        queue['declines'] = declines.get(name)
        queue['declared'] = (declared.get(name) or {}).get('line', '')
        queue['declared_state'] = ('active' if (declared.get(name) or {}).get('active')
                                   else 'future' if (declared.get(name) or {}).get('future')
                                   else '')
        queue['description'] = meta.get('description', '')
        queue['tier'] = meta.get('tier') or queue.get('tier') or ''
        queue['canary'] = canary_health.get(name, 'unknown')
        queue['canary_pct'] = canary_pct.get(name, '')
        queue['canary_njobs'] = canary_njobs.get(name)
        queue['last_use'] = last_use.get(name)
        queue['spark'] = _spark_svg(spark_sites.get(name))
        # The pool the queue's workers wait in: what share of it is
        # claimed, and how many jobs are idle ahead of ours.
        pool = pools.get(name)
        if pool:
            fraction = pool.get('claimed_fraction')
            queue['pool_label'] = pool.get('label')
            queue['pool_full'] = (round(100 * fraction) if fraction is not None
                                  else None)
            pool_queue = pool.get('queue') or {}
            queue['pool_idle'] = pool_queue.get('idle')
            # The two pools count different things: the SCDF collector
            # answers for the whole pool, the OSG submit host only for
            # the workers we ourselves put there. The cell says which.
            queue['pool_idle_scope'] = (
                'jobs waiting in {}, {}'.format(pool.get('label'),
                                             pool_queue.get('scope'))
                if pool_queue.get('scope') else None)
        # Schedconfig mixes caps in resource_type (GRID vs cloud/gpu);
        # display lowercase throughout.
        if queue.get('resource_type'):
            queue['resource_type'] = queue['resource_type'].lower()

    filter_fields = [
        ('status', 'Status'),
        ('canary', 'Canary'),
        ('resource_type', 'Resource Type'),
        ('type', 'Queue Type'),
        ('country', 'Region'),
        ('tier', 'Tier'),
    ]
    # Options come from the full set, so a chosen filter does not empty the
    # other filter bars.
    # Tier options rank T1, T2, ... then Opp, not alphabetically.
    def _tier_rank(v):
        if v.startswith('T') and v[1:].isdigit():
            return (0, int(v[1:]), v)
        if v == 'Opp':
            return (1, 0, v)
        return (2, 0, v)

    filters = []
    selected = {}
    for key, label in filter_fields:
        value = (request.GET.get(key) or '').strip()
        selected[key] = value
        counts = Counter((q.get(key) or '') for q in queues if q.get(key))
        ordered = sorted(counts, key=_tier_rank) if key == 'tier' else sorted(counts)
        filters.append({
            'key': key, 'label': label, 'selected': value,
            'options': [{'value': v, 'count': counts[v]} for v in ordered],
        })
    for key, value in selected.items():
        if value:
            queues = [q for q in queues if (q.get(key) or '') == value]

    # What the OSG submission excludes, and what the payload declined.
    declines_rows = sorted(
        ({'queue': q, **d} for q, d in declines.items()
         if q not in settings.CANARY_CLOSED_QUEUES),
        key=lambda r: r['count'], reverse=True)

    return render(request, 'monitor_app/epic_queues_list.html', {
        'queues': queues,
        # Reported by the submit host where it has reported, declared
        # otherwise, and the page states which (_exclusions_context).
        **_exclusions_context(),
        'declines_rows': declines_rows,
        'declines_days': SPARK_SPAN_DAYS,
        'node_decline_rows': _node_declines_product(),
        'batch_knowledge': _batch_knowledge(),
        'filters': filters,
        'active_filters': [
            {'label': f['label'], 'value': f['selected']}
            for f in filters if f['selected']
        ],
        'clear_all_url': reverse('monitor_app:epic_queues_list'),
        'any_filter': any(selected.values()),
        'total_count': result.get('count', 0),
    })


def _queue_observed_product(queue_name):
    """What the queue delivered, cached: the query scans a month of jobs.

    The declared schedconfig says what a queue offers; this is its observed
    counterpart (swf inflight swf-node-map-benchmarks)."""
    from ..cached_product import get_product
    product = get_product(
        f'epic_queue_observed:{queue_name}:v3',
        lambda: queue_observed(queue_name, days=30),
        ttl_seconds=60 * 60, async_first_fill=True)
    return (product or {}).get('value') or {}


def _with_measurements(observed, queue_name):
    """The node measurement store's CPU seconds per event, simulation and
    reconstruction, beside each processor of the observed section: the
    job-weighted mean over the queue's workloads (site-canary
    docs/MEASUREMENTS.md). A database read; the product is not rebuilt."""
    processors = list((observed or {}).get('processors') or [])
    if not processors:
        return observed
    try:
        from canary.store.measure import queue_summary
        measured = queue_summary(queue_name)
    except Exception as e:                                   # noqa: BLE001
        logger.error('node measurements unreadable for %s: %s', queue_name, e)
        return observed
    out = dict(observed)
    rows = []
    for entry in processors:
        entry = dict(entry)
        stages = measured.get(entry.get('processor'), {})
        sim = stages.get('simulation') or {}
        reco = stages.get('reconstruction') or {}
        entry['sim_cpu_per_event'] = (round(sim['mean'], 2)
                                      if sim.get('mean') is not None else None)
        entry['reco_cpu_per_event'] = (round(reco['mean'], 2)
                                       if reco.get('mean') is not None else None)
        entry['measured_jobs'] = max(sim.get('jobs', 0), reco.get('jobs', 0))
        rows.append(entry)
    out['processors'] = rows
    out['measured'] = any(r['measured_jobs'] for r in rows)
    return out


def epic_queue_detail(request, queue_name):
    """Full schedconfig for a single ePIC queue."""
    import json as json_mod
    try:
        from monitor_app.models import PandaQueue
        panda_queue = PandaQueue.objects.filter(queue_name=queue_name).first()
    except Exception:
        logger.exception("PandaQueue lookup failed for %s", queue_name)
        panda_queue = None
    result = get_queue(queue_name)
    if 'error' in result:
        return render(request, 'monitor_app/epic_queue_detail.html', {
            'error': result['error'],
            'queue_name': queue_name,
            'panda_queue_metadata': (panda_queue.metadata if panda_queue else {}),
            'description': ((panda_queue.metadata if panda_queue else {}) or {}).get('description', ''),
        })
    config = result['queue']

    # Separate into sections for readability
    identity_keys = [
        'panda_queue', 'name', 'nickname', 'siteid', 'site', 'panda_site',
        'atlas_site', 'gocname', 'id',
    ]
    status_keys = [
        'status', 'state', 'rc_site_state', 'state_comment', 'state_update',
        'last_modified', 'last_update',
    ]
    resource_keys = [
        'resource_type', 'type', 'capability', 'corecount', 'corepower',
        'maxrss', 'meanrss', 'minrss', 'maxtime', 'mintime', 'maxwdir',
        'maxinputsize', 'timefloor', 'vo_name',
    ]
    location_keys = [
        'region', 'country', 'cloud', 'tier', 'tier_level', 'rc', 'rc_site',
        'rc_country',
    ]
    container_keys = [
        'container_type', 'container_options', 'is_cvmfs',
    ]
    pilot_keys = [
        'pilot_version', 'pilot_manager', 'python_version', 'jobseed',
    ]

    def _section(keys):
        return {k: config[k] for k in keys if k in config}

    sections = [
        ('Identity', _section(identity_keys)),
        ('Status', _section(status_keys)),
        ('Resources', _section(resource_keys)),
        ('Location', _section(location_keys)),
        ('Container', _section(container_keys)),
        ('Pilot', _section(pilot_keys)),
    ]

    # Everything else goes in "Other"
    shown = set()
    for _, s in sections:
        shown.update(s.keys())
    other = {k: v for k, v in config.items() if k not in shown}

    # The same outcomes pie the jobs page shows when filtered to this
    # queue, over the standing 2-week window, or the hours= window the
    # computing-centre floor's links carry (hours=12, Torre Wenaus,
    # 2026-10-22). The embedded site history that stood beside it is
    # gone: _jobs_site_pie_product.
    outcomes_days = 14
    try:
        hours = float(request.GET.get('hours') or 0)
    except ValueError:
        hours = 0
    if hours > 0:
        outcomes_days = hours / 24
        if outcomes_days == int(outcomes_days):
            outcomes_days = int(outcomes_days)
    site_outcomes_pie = None
    try:
        site_outcomes_pie = _jobs_site_pie_product(
            outcomes_days, queue_name, request.GET.get('refresh') == '1')['value']
    except Exception as e:                                   # noqa: BLE001
        logger.error('site outcomes pie failed for queue detail: %s', e)

    # What CRIC declares for the queue, in force and coming, and the
    # history (CONTINUOUS_PRODUCTION.md, Declared downtime).
    from ..declared import for_detail_page
    declared_now, declared_history = for_detail_page('queue', queue_name)
    return render(request, 'monitor_app/epic_queue_detail.html', {
        'queue_name': queue_name,
        'panda_queue_metadata': (panda_queue.metadata if panda_queue else {}),
        'description': ((panda_queue.metadata if panda_queue else {}) or {}).get('description', ''),
        'declared_now': declared_now,
        'declared_history': declared_history,
        'sections': sections,
        'other': other,
        'config_json': json_mod.dumps(config, indent=2, default=str),
        'site_outcomes_pie': site_outcomes_pie,
        'outcomes_window_label': ('last 2 weeks' if outcomes_days == 14
                                  else _window_label(outcomes_days)),
        'declines': _landing_declines_product().get(queue_name),
        'observed': _with_measurements(_queue_observed_product(queue_name), queue_name),
        'declines_days': SPARK_SPAN_DAYS,
        'submission': _reported_submission(queue_name),
        # How the harvester fetches this queue's jobs, from its host
        # reporter's stored record (docs/HARVESTER_REPORTER.md).
        'harvester': _reported_harvester(queue_name),
        # How full the batch pool this queue's workers wait in is, and
        # how deep the queue ahead of them; from the pool reporter's
        # stored record, never a collector call in the render.
        'pool': readings_by_queue([queue_name]).get(queue_name),
        # The queue's own workers in that pool: waiting now, and what
        # the ones that started waited (docs/POOL_REPORTER.md).
        'workers': worker_reading(queue_name, refresh=request.GET.get('refresh') == '1'),
        # What the node harness reported across the queue's Event Service
        # jobs (swf-epicprod NODE_EVENT_DISPATCHER.md): a cached product,
        # None for a queue that ran none in the window.
        'es': es_reading(queue_name, refresh=request.GET.get('refresh') == '1'),
    })


@login_required
def epic_queue_description_update(request, queue_name):
    """Save the operator-written description for a queue.

    The description is held in the local model's ``metadata`` JSON rather than
    in the mirrored schedconfig: the sync writers replace ``config_data`` and
    leave ``metadata`` alone, so the text survives every refresh. The local
    row is created on demand, since most queues are only known from
    schedconfig until somebody annotates them.
    """
    from monitor_app.models import PandaQueue

    if request.method != 'POST':
        return redirect('monitor_app:epic_queue_detail', queue_name=queue_name)

    queue, _created = PandaQueue.objects.get_or_create(
        queue_name=queue_name,
        defaults={'config_data': {}, 'metadata': {}},
    )
    metadata = dict(queue.metadata or {})
    metadata['description'] = (request.POST.get('description') or '').strip()
    metadata['description_updated_by'] = request.user.get_username()
    metadata['description_updated_at'] = timezone.now().isoformat()
    queue.metadata = metadata
    queue.save(update_fields=['metadata', 'updated_at'])
    return redirect('monitor_app:epic_queue_detail', queue_name=queue_name)
