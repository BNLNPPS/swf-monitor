"""
PanDA database query functions for ePIC production monitoring.

All functions are synchronous — they use django.db.connections['panda']
directly. Callers in async contexts should wrap with sync_to_async.
"""

import logging
import json
import re
from swf_epicprod.payload import metric_keys
from datetime import datetime, timedelta, timezone as dt_timezone
from urllib.parse import unquote
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.db import connections

from .. import payload_logs
from ..error_corrections import apply_to_summary
from ..error_corrections import exit_counts_of as _exit_counts_of

from .constants import (
    PANDA_SCHEMA, LIST_FIELDS, ERROR_FIELDS, DIAGNOSE_EXTRA_FIELDS,
    ERROR_COMPONENTS, FAULTY_STATUSES, TASK_LIST_FIELDS,
    STUDY_FIELDS, FILE_FIELDS, JOB_STATUS_CATEGORIES,
    ES_JOB_FLAVORS, ES_RANGE_STATUS, ES_RANGE_DONE, ES_TASKBUFFER_CODES,
    FG_SUBSTATUS,
)
from .sql import (
    build_union_query, build_count_query,
    build_task_query, build_task_count_query,
    build_union_query_dt, build_union_count, build_union_count_by_field,
    build_task_count, build_task_count_by_field,
    build_search_clauses,
    row_to_dict, extract_errors, like_or_eq, site_clause,
)

logger = logging.getLogger(__name__)

TERMINAL_TASK_STATUSES = ('done', 'failed', 'aborted', 'broken', 'finished')
STALE_TASK_DAYS = 60
PSEUDO_TASK_DATASETS = {'seq_number', 'pseudo_dataset'}

# NERSC Perlmutter jobs publish their per-job pilot & slurm logs here.
# Pattern: <base>/<queue>/<pandaid>/{pilotlog.txt, slurm-<id>-task<N>-panda<pid>.out}
_NERSC_PORTAL_BASE = "https://portal.nersc.gov/cfs/m3763/panda/jobs"
# A job in one of these states publishes no further logs, so its listing is
# captured once and read from disk thereafter.
_NERSC_PORTAL_FINAL_STATES = ('finished', 'failed', 'cancelled', 'closed')
_PANDA_CLIENT_PROCESSING_RE = re.compile(r'^panda-client-[0-9][A-Za-z0-9._-]*-(jedi-.+)$')
# One person, one name on every user facet and column. PanDA records a
# task's owner as the OIDC display name ("Sakib Rahman"); PCS records the
# login of the account that acted (srahman on pandaserver02, rahmans1 on
# the external face), and the effective-owner substitution puts the login
# on a PCS-submitted task. The equivalences live in SysConfig
# (``panda_user_equivalences``: display name -> its logins), seeded with
# what is known, edited on the System page as people arrive.
PANDA_USER_EQUIVALENCES_KEY = 'panda_user_equivalences'
_PANDA_USER_EQUIVALENCES_DEFAULT = {
    'Torre Wenaus': ['wenaus', 'wenauseic'],
    'Sakib Rahman': ['srahman', 'srahman1', 'rahmans1'],
}
_equivalences_cache = {'at': 0.0, 'forward': {}, 'reverse': {}}


def _user_equivalences():
    """{display name: [logins]} from SysConfig, read at most once a minute."""
    import time
    now = time.monotonic()
    if now - _equivalences_cache['at'] < 60 and _equivalences_cache['forward']:
        return _equivalences_cache['forward'], _equivalences_cache['reverse']
    forward = dict(_PANDA_USER_EQUIVALENCES_DEFAULT)
    try:
        from monitor_app.models import SysConfig
        value = SysConfig.get_setting(PANDA_USER_EQUIVALENCES_KEY,
                                      _PANDA_USER_EQUIVALENCES_DEFAULT)
        if isinstance(value, dict):
            forward = {str(k): [str(v) for v in (vals or [])]
                       for k, vals in value.items() if k}
        else:
            logger.error('%s is not a mapping of display name to logins: %r; '
                         'using the defaults', PANDA_USER_EQUIVALENCES_KEY, value)
    except Exception as e:                                    # noqa: BLE001
        logger.warning('user equivalences unread: %s', e)
    reverse = {name: canonical for canonical, names in forward.items()
               for name in (canonical, *names)}
    _equivalences_cache.update(at=now, forward=forward, reverse=reverse)
    return forward, reverse


def _display_processing_type(value):
    value = value or ''
    m = _PANDA_CLIENT_PROCESSING_RE.match(value)
    if m:
        return f'panda-client-{m.group(1)}'
    return value or 'None'


def _processing_type_filter_value(value):
    value = value or ''
    m = _PANDA_CLIENT_PROCESSING_RE.match(value)
    if m:
        return f'panda-client-%-{m.group(1)}'
    return value or '__blank__'


def _aggregate_processing_type_counts(rows):
    counts = {}
    filter_values = {}
    for raw_value, count in rows:
        label = _display_processing_type(raw_value)
        counts[label] = counts.get(label, 0) + count
        filter_values[label] = _processing_type_filter_value(raw_value)
    return [
        (label, count, filter_values[label])
        for label, count in sorted(counts.items(), key=lambda item: item[1], reverse=True)
    ]


def _canonical_user(value):
    _forward, reverse = _user_equivalences()
    return reverse.get(value, value)


def _user_filter_values(value):
    forward, _reverse = _user_equivalences()
    canonical = _canonical_user(value)
    values = {canonical}
    values.update(forward.get(canonical, ()))
    return sorted(v for v in values if v)


# PCS created_by values that are record-keeping automation, not task
# owners: the sweeps and the nightly sync create ProdTask records for
# PanDA tasks they discover, so their created_by is provenance of the
# record, not ownership of the task. These never override the PanDA
# username in owner displays or owner filters.
PCS_AUTOMATION_ACTORS = ('nightly_cron', 'association_sweep', 'prodops_agent')


def _pcs_owner_map(jeditaskids):
    """Return {jediTaskID: PCS created_by} for PanDA tasks linked to PCS."""
    ids = [int(tid) for tid in set(jeditaskids or []) if tid]
    if not ids:
        return {}
    try:
        from pcs.models import PandaTasks
        return {
            int(jedi_task_id): _canonical_user(created_by)
            for jedi_task_id, created_by in PandaTasks.objects
            .filter(jedi_task_id__in=ids)
            .exclude(prod_task__created_by__in=PCS_AUTOMATION_ACTORS)
            .values_list('jedi_task_id', 'prod_task__created_by')
            if jedi_task_id and created_by
        }
    except Exception as e:
        logger.warning("_pcs_owner_map failed: %s", e)
        return {}


def _pcs_taskids_for_owner(username):
    """Return linked PanDA task IDs owned, and linked IDs owned by others."""
    if not username:
        return [], []
    try:
        from pcs.models import PandaTasks
        linked = (PandaTasks.objects
                  .filter(jedi_task_id__isnull=False)
                  .exclude(prod_task__created_by__in=PCS_AUTOMATION_ACTORS))
        if '%' in username:
            variants = [v.replace('%', '') for v in _user_filter_values(username)]
            owner_ids = set()
            for needle in variants:
                owner_ids.update(
                    int(jedi_task_id)
                    for jedi_task_id in linked
                    .filter(prod_task__created_by__contains=needle)
                    .values_list('jedi_task_id', flat=True)
                    if jedi_task_id
                )
        else:
            owner_ids = {
                int(jedi_task_id)
                for jedi_task_id in linked
                .filter(prod_task__created_by__in=_user_filter_values(username))
                .values_list('jedi_task_id', flat=True)
                if jedi_task_id
            }
        other_ids = {
            int(jedi_task_id)
            for jedi_task_id in linked.values_list('jedi_task_id', flat=True)
            if jedi_task_id and int(jedi_task_id) not in owner_ids
        }
        return sorted(owner_ids), sorted(other_ids)
    except Exception as e:
        logger.warning("_pcs_taskids_for_owner failed: %s", e)
        return [], []


def _in_clause(field, values):
    placeholders = ', '.join(['%s'] * len(values))
    return f'"{field}" IN ({placeholders})', list(values)


def _effective_username_filter(db_field, username):
    """Filter by displayed owner: PCS created_by for linked tasks, raw PanDA otherwise."""
    raw_values = _user_filter_values(username)
    owner_ids, other_ids = _pcs_taskids_for_owner(username)
    clauses = []
    params = []

    if owner_ids:
        owner_clause, owner_params = _in_clause('jeditaskid', owner_ids)
        clauses.append(owner_clause)
        params.extend(owner_params)

    raw_parts = []
    raw_params = []
    for raw_value in raw_values:
        raw_clause, raw_val = like_or_eq(db_field, raw_value)
        raw_parts.append(raw_clause)
        raw_params.append(raw_val)
    raw_clause = '(' + ' OR '.join(raw_parts) + ')'
    if other_ids:
        other_clause, other_params = _in_clause('jeditaskid', other_ids)
        raw_clause = f'({raw_clause} AND NOT {other_clause})'
        raw_params.extend(other_params)
    clauses.append(raw_clause)
    params.extend(raw_params)

    return '(' + ' OR '.join(clauses) + ')', params


def _apply_effective_owners(rows, user_field):
    owner_map = _pcs_owner_map([row.get('jeditaskid') for row in rows])
    if not owner_map:
        return rows
    for row in rows:
        owner = owner_map.get(row.get('jeditaskid'))
        if owner:
            row[user_field] = owner
        elif row.get(user_field):
            row[user_field] = _canonical_user(row[user_field])
    return rows


def _apply_processing_type_display(rows):
    for row in rows:
        if 'processingtype' in row:
            row['processingtype_raw'] = row.get('processingtype')
            row['processingtype'] = _display_processing_type(row.get('processingtype'))
    return rows


def _aggregate_effective_user_counts(rows):
    owner_map = _pcs_owner_map([row[1] for row in rows])
    counts = {}
    for raw_user, jeditaskid, count in rows:
        user = owner_map.get(jeditaskid) or _canonical_user(raw_user)
        counts[user] = counts.get(user, 0) + count
    return sorted(counts.items(), key=lambda item: item[1], reverse=True)


def harvester_instances():
    """Every harvester instance PanDA knows, with the time it last reached
    the server (``harvester_instances.lastupdate``, written on each of its
    calls) and that age in seconds. A harvester that cannot reach the server
    stops advancing it, whatever the cause."""
    sql = f"""
        SELECT "harvester_id", "hostname", "sw_version", "lastupdate",
               EXTRACT(EPOCH FROM (now() AT TIME ZONE 'UTC') - "lastupdate") AS age_s
        FROM "{PANDA_SCHEMA}"."harvester_instances"
        ORDER BY "harvester_id"
    """
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(sql)
            columns = [col[0] for col in cursor.description]
            rows = [row_to_dict(row, columns) for row in cursor.fetchall()]
    except Exception as e:
        logger.error("harvester_instances failed: %s", e)
        return {'error': str(e)}
    for row in rows:
        row['age_s'] = None if row.get('age_s') is None else int(row['age_s'])
    return {'instances': rows}


PILOT_WINDOW_DAYS = 14


def queue_supply(waiting_hours=24):
    """Per queue with jobs waiting in PanDA: the jobs waiting and on a slot,
    how many production jobs have waited ``waiting_hours`` or longer, and its
    pilots since the last one that worked (Harvester's workers of the last
    PILOT_WINDOW_DAYS days): how many ended without working, since when, and
    the newest one's message. A pilot worked when it ended ``finished`` or is
    running now. Times are UTC. Read by the queue_stalled alarm."""
    from .census import NOT_STARTED, RUNNING
    jobs_sql = f"""
        SELECT "computingsite" AS queue,
               count(*) FILTER (WHERE "jobstatus" = ANY(%s)) AS waiting,
               count(*) FILTER (WHERE "jobstatus" = ANY(%s)) AS running,
               count(*) FILTER (WHERE "jobstatus" = ANY(%s)
                   AND "processingtype" = 'epicproduction'
                   AND "statechangetime" < (now() AT TIME ZONE 'UTC') - make_interval(hours => %s)
               ) AS waiting_long
        FROM "{PANDA_SCHEMA}"."jobsactive4"
        GROUP BY 1
    """
    pilots_sql = f"""
        WITH w AS (
            SELECT "computingsite" AS queue, "status", "diagmessage",
                   COALESCE("endtime", "lastupdate") AS ended
            FROM "{PANDA_SCHEMA}"."harvester_workers"
            WHERE "computingsite" = ANY(%s)
              AND "submittime" > (now() AT TIME ZONE 'UTC') - make_interval(days => %s)
        ), good AS (
            SELECT queue, max(ended) FILTER (WHERE "status" = 'finished') AS last_worked,
                   count(*) FILTER (WHERE "status" = 'running') AS running,
                   count(*) FILTER (WHERE "status" = 'submitted') AS pending
            FROM w GROUP BY queue
        )
        SELECT g.queue, g.last_worked, g.running, g.pending,
               count(w.ended) AS failed, min(w.ended) AS first_failed,
               (array_agg(w."diagmessage" ORDER BY w.ended DESC)
                FILTER (WHERE w.ended IS NOT NULL))[1] AS message
        FROM good g LEFT JOIN w ON w.queue = g.queue
             AND w."status" IN ('cancelled', 'failed', 'missed')
             AND (g.last_worked IS NULL OR w.ended > g.last_worked)
        GROUP BY 1, 2, 3, 4
    """
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(jobs_sql, [list(NOT_STARTED), list(RUNNING),
                                      list(NOT_STARTED), int(waiting_hours)])
            columns = [col[0] for col in cursor.description]
            queues = {row[0]: row_to_dict(row, columns) for row in cursor.fetchall()}
            queues = {name: q for name, q in queues.items() if q['waiting']}
            cursor.execute(pilots_sql, [list(queues), PILOT_WINDOW_DAYS])
            columns = [col[0] for col in cursor.description]
            for row in cursor.fetchall():
                pilots = row_to_dict(row, columns)
                queues[pilots.pop('queue')]['pilots'] = pilots
    except Exception as e:
        logger.error("queue_supply failed: %s", e)
        return {'error': str(e)}
    return {'waiting_hours': int(waiting_hours),
            'queues': sorted(queues.values(), key=lambda q: q['queue'])}


def image_mismatch(queues):
    """Of ``queues``, the activated jobs whose container image the queue's
    pilots do not serve, by task: no pilot is given them, and Harvester starts
    pilots for them all the same. ``problem`` is the reason dispatch admission
    gives (swf_epicprod.queues.image_problem). Times are UTC. Read by the
    image_mismatch alarm."""
    from swf_epicprod.queues import dispatch_capabilities, image_problem
    sql = f"""
        SELECT "computingsite" AS queue, "jeditaskid", "produsername", "container_name" AS image,
               count(*) AS jobs, min("pandaid") AS pandaid, min("statechangetime") AS since
        FROM "{PANDA_SCHEMA}"."jobsactive4"
        WHERE "jobstatus" = 'activated' AND "computingsite" = ANY(%s)
        GROUP BY 1, 2, 3, 4 ORDER BY 1, 2
    """
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(sql, [list(queues)])
            columns = [col[0] for col in cursor.description]
            waiting = [row_to_dict(row, columns) for row in cursor.fetchall()]
        served = dispatch_capabilities() if waiting else {}
    except Exception as e:
        logger.error("image_mismatch failed: %s", e)
        return {'error': str(e)}
    tasks = []
    for task in waiting:
        capability = served.get(task['queue']) or {}
        if capability.get('mode') not in ('any', 'bound'):
            return {'error': f"{task['queue']}: the image its pilots serve is not known: "
                             f"{capability.get('error') or 'no report'}"}
        problem = image_problem(task['image'], capability)
        if problem:
            tasks.append(dict(task, problem=problem, served=capability.get('images') or []))
    return {'queues': list(queues), 'tasks': tasks}


def _get_task_record(jeditaskid):
    sql = f"""
        SELECT *
        FROM "{PANDA_SCHEMA}"."jedi_tasks"
        WHERE "jeditaskid" = %s
    """
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(sql, [jeditaskid])
            row = cursor.fetchone()
            if not row:
                return {}
            columns = [col[0] for col in cursor.description]
            return row_to_dict(row, columns)
    except Exception as e:
        logger.error("_get_task_record failed: %s", e)
        return {}


def _get_task_datasets(jeditaskid):
    fields = [
        'datasetname', 'type', 'streamname', 'status',
        'nfiles', 'nfilesfinished', 'nfilesfailed', 'nfilesused',
        'nevents', 'neventsused', 'site', 'destination',
    ]
    field_list = ', '.join(f'"{field}"' for field in fields)
    sql = f"""
        SELECT {field_list}
        FROM "{PANDA_SCHEMA}"."jedi_datasets"
        WHERE "jeditaskid" = %s
        ORDER BY "datasetid"
    """
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(sql, [jeditaskid])
            datasets = [row_to_dict(row, fields) for row in cursor.fetchall()]
    except Exception as e:
        logger.error("_get_task_datasets failed: %s", e)
        return []
    visible = []
    for dataset in datasets:
        if (
            dataset.get('type') == 'pseudo_input'
            or (dataset.get('type') or '').startswith('tmpl_')
            or dataset.get('datasetname') in PSEUDO_TASK_DATASETS
        ):
            continue
        nfiles = dataset.get('nfiles') or 0
        finished = dataset.get('nfilesfinished') or 0
        failed = dataset.get('nfilesfailed') or 0
        dataset['files_percent'] = round(100 * (finished + failed) / nfiles, 1) if nfiles else None
        dataset['rse'] = dataset.get('destination') or dataset.get('site') or ''
        visible.append(dataset)
    return visible


def _format_task_job_parameter(param):
    if not isinstance(param, dict):
        return {'label': 'Parameter', 'value': str(param)}
    if param.get('type') == 'template':
        if (
            param.get('param_type') == 'pseudo_input'
            or param.get('dataset') in PSEUDO_TASK_DATASETS
        ):
            return None
        bits = []
        if param.get('dataset'):
            bits.append(f"dataset={param.get('dataset')}")
        if param.get('value'):
            bits.append(f"value={param.get('value')}")
        return {'label': f"{param.get('param_type') or 'Template'} template", 'value': ', '.join(bits)}
    if param.get('type') == 'constant':
        value = (param.get('value') or '').strip()
        if not value or value in {'"', '-p "'}:
            return None
        source_match = re.search(r'--sourceURL\s+(\S+)', value)
        if source_match:
            return {'label': 'Source URL', 'value': source_match.group(1)}
        if value.startswith('-r '):
            return {'label': 'Work directory', 'value': value[3:].strip()}
        if value.startswith('-a '):
            return {'label': 'Sandbox', 'value': value[3:].strip()}
        return {'label': 'Payload command', 'value': unquote(value).strip('"')}
    return {'label': param.get('type') or 'Parameter', 'value': str(param)}


def _get_task_parameters(jeditaskid):
    sql = f"""
        SELECT "taskparams"
        FROM "{PANDA_SCHEMA}"."jedi_taskparams"
        WHERE "jeditaskid" = %s
    """
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(sql, [jeditaskid])
            row = cursor.fetchone()
    except Exception as e:
        logger.error("_get_task_parameters failed: %s", e)
        return {}, []
    if not row or not row[0]:
        return {}, []
    raw = row[0]
    try:
        params = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return {'raw': raw}, [raw]
    job_params = params.get('jobParameters') if isinstance(params, dict) else None
    if not isinstance(job_params, list):
        return params, []
    items = [
        item for item in (_format_task_job_parameter(param) for param in job_params)
        if item and item.get('value') not in (None, '')
    ]
    if not any(item.get('label') == 'Source URL' for item in items) and params.get('sourceURL'):
        items.insert(0, {'label': 'Source URL', 'value': params.get('sourceURL')})
    return params, items


def _nersc_portal_cache_path(pandaid):
    """Where the captured portal listing for a job lives."""
    import os
    from django.conf import settings
    root = getattr(settings, 'SWF_TMP_DIR', '/data/swf-tmp')
    return os.path.join(root, 'nersc-portal', f'{pandaid}.json')


_JOB_FINAL_STATES = ('finished', 'failed', 'cancelled', 'closed', 'merging')
_LOG_CHECK_TIMEOUT_S = 2


def _log_url_present(url):
    """Whether the file behind a log link is there: True, False (the host
    answered 404), or None (no answer within the bound). One HEAD, two
    seconds, so a slow or dead host costs the page that and no more."""
    import requests
    try:
        r = requests.head(url, timeout=_LOG_CHECK_TIMEOUT_S, allow_redirects=True)
    except requests.RequestException:
        return None
    if r.status_code == 404:
        return False
    if r.status_code < 400:
        return True
    return None


def _prune_dead_log_urls(job, log_urls):
    """Keep only the log links whose file is there. Two forms are known:

    - the PanDA server cache (``https://pandaserver01…/cache/…_gz.out``),
      where harvester uploads a worker's stdout alone and the server
      times files out of the cache: the stderr and batch-log variants
      never exist there, and the stdout link is asked for;
    - a condor submit host's ``condor_logs`` tree, where ``.out``,
      ``.err`` and ``.log`` are copied when the job ends, and are asked
      for once the job has.

    Returns (log_urls, note); the note says what was left out and why.
    """
    pruned = dict(log_urls)
    notes = []
    stdout = str(pruned.get('pilot_stdout') or '')
    if '/cache/' in stdout and 'pandaserver' in stdout:
        for key in ('pilot_stderr', 'batch_log'):
            if '/cache/' in str(pruned.get(key) or ''):
                pruned.pop(key, None)
        present = _log_url_present(stdout)
        if present is False:
            pruned.pop('pilot_stdout', None)
            notes.append("The harvester's stdout of this job has timed out of the PanDA "
                         "server cache and is no longer on the server. Harvester uploads "
                         "stdout only.")
        elif present is None:
            notes.append("The PanDA server did not answer whether the harvester's stdout is "
                         "still in its cache; the link may have timed out. Harvester uploads "
                         "stdout only.")
        else:
            notes.append("Harvester uploads the worker's stdout only; the server times it "
                         "out of its cache after a retention period.")
    elif 'condor_logs' in stdout:
        if str(job.get('jobstatus') or '') not in _JOB_FINAL_STATES:
            notes.append("The condor logs are copied to the submit host when the job ends; "
                         "until then these links answer 404.")
        else:
            gone = [k for k in ('pilot_stdout', 'pilot_stderr', 'batch_log')
                    if pruned.get(k) and _log_url_present(pruned[k]) is False]
            for k in gone:
                pruned.pop(k, None)
            if gone:
                notes.append("The condor logs of this job are no longer on the submit host "
                             "(timed out of its log directory).")
    return pruned, ' '.join(notes)


def _nersc_portal_log_urls(computingsite, pandaid, *, fetch=True, capture=False):
    """Perlmutter log URLs, from the captured listing or from the portal.

    The slurm task filename contains a per-allocation task index not stored in
    our DB, so the names come from the portal's Apache autoindex. A page render
    never reaches the portal: it passes ``fetch=False`` and reads the copy
    captured off the request path by the epicprod inventory sync. The listing
    is captured only for a job in a final state, where it no longer changes.
    Returns ``None`` when nothing is on disk and no fetch is allowed, or when
    the fetch fails.
    """
    import os
    cache_path = _nersc_portal_cache_path(pandaid)
    try:
        with open(cache_path) as fh:
            return json.load(fh)
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        logger.warning("NERSC portal listing cache unreadable for %s: %s",
                       pandaid, e)
    if not fetch:
        return None
    import requests
    log_dir = f"{_NERSC_PORTAL_BASE}/{computingsite}/{pandaid}/"
    try:
        resp = requests.get(log_dir, timeout=5)
        if resp.status_code != 200:
            return None
    except Exception as e:
        logger.warning("NERSC portal dir fetch failed for %s: %s", pandaid, e)
        return None
    # The published names vary by layout generation: the pilot log is
    # 'pilotlog.txt' or 'pilotlog-task<N>.txt'; the per-task Slurm files
    # 'slurm-<id>-task<N>-panda<id>.out' or 'slurm<id>-task<N>.out' with
    # an '.err' twin; the worker's own Slurm output 'slurm-<id>.out';
    # and the payload's stdout/stderr under 'PanDA_Pilot-<pandaid>/'.
    # Every name comes from the listing itself, never assumed.
    names = re.findall(r'href="([^"/]+/?)"', resp.text)
    result = {'nersc_log_dir': log_dir}
    for name in names:
        if re.fullmatch(r'pilotlog(-task\d+)?\.txt', name):
            result['pilot_log'] = log_dir + name
        elif re.fullmatch(r'slurm-?\d+-task\d+(-panda\d+)?\.out', name):
            result['slurm_task_stdout'] = log_dir + name
        elif re.fullmatch(r'slurm-?\d+-task\d+(-panda\d+)?\.err', name):
            result['slurm_task_stderr'] = log_dir + name
        elif re.fullmatch(r'slurm-?\d+\.out', name):
            result['slurm_worker_stdout'] = log_dir + name
        elif name == f'PanDA_Pilot-{pandaid}/':
            result['payload_stdout'] = log_dir + name + 'payload.stdout'
            result['payload_stderr'] = log_dir + name + 'payload.stderr'
    if capture and len(result) > 1:
        try:
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            tmp = f'{cache_path}.tmp.{os.getpid()}'
            with open(tmp, 'w') as fh:
                json.dump(result, fh)
            os.replace(tmp, cache_path)
        except OSError as e:
            logger.warning("NERSC portal listing not captured for %s: %s",
                           pandaid, e)
    return result


def _bulk_destinationse(pandaids):
    """Look up destinationse (destination storage element) for a batch of jobs.

    The destination SE — the Rucio storage element where output files are
    written — is stored per-file in filestable4, not in the jobs table.
    Returns {pandaid: destinationse} for jobs that have one.
    """
    if not pandaids:
        return {}
    conn = connections['panda']
    placeholders = ','.join(['%s'] * len(pandaids))
    sql = f"""
        SELECT DISTINCT "pandaid", "destinationse"
        FROM "{PANDA_SCHEMA}"."filestable4"
        WHERE "pandaid" IN ({placeholders})
          AND "destinationse" IS NOT NULL
    """
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, list(pandaids))
            return {row[0]: row[1] for row in cursor.fetchall()}
    except Exception:
        logger.exception("_bulk_destinationse failed")
        return {}


def job_completion_details(pandaids):
    """Return lightweight completion/error details for visible jobs.

    This reads only jobsactive4/jobsarchived4 columns. It deliberately does not
    fetch files, harvester records, pilot logs, or run log analysis; the single
    job detail page owns that deeper path.
    """
    ids = [int(pandaid) for pandaid in (pandaids or []) if pandaid]
    if not ids:
        return {}
    fields = ['pandaid', 'attemptnr', 'maxattempt', *ERROR_FIELDS]
    placeholders = ','.join(['%s'] * len(ids))
    field_list = ', '.join(f'"{field}"' for field in fields)
    sql = f"""
        SELECT {field_list} FROM "{PANDA_SCHEMA}"."jobsactive4"
            WHERE "pandaid" IN ({placeholders})
        UNION ALL
        SELECT {field_list} FROM "{PANDA_SCHEMA}"."jobsarchived4"
            WHERE "pandaid" IN ({placeholders})
    """
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(sql, ids + ids)
            details = {}
            for row in cursor.fetchall():
                item = row_to_dict(row, fields)
                errors = extract_errors(item)
                # No exhaustion flag here: the job record's maxattempt equals
                # its own attemptnr in JEDI, so no per-record predicate can
                # tell a final failure from a retried one. File-level
                # accounting (jedi_datasets) owns that; see
                # _get_task_job_counts.
                details[item['pandaid']] = {
                    'attemptnr': item.get('attemptnr'),
                    'maxattempt': item.get('maxattempt'),
                    'errors': errors,
                }
            return details
    except Exception:
        logger.exception("job_completion_details failed")
        return {}


def _stale_task_filter():
    """Exclude non-terminal tasks created more than STALE_TASK_DAYS ago."""
    cutoff = timezone.now() - timedelta(days=STALE_TASK_DAYS)
    placeholders = ', '.join(['%s'] * len(TERMINAL_TASK_STATUSES))
    clause = f'NOT ("creationdate" < %s AND "status" NOT IN ({placeholders}))'
    return {'clause': clause, 'params': [cutoff, *TERMINAL_TASK_STATUSES]}


def list_jobs(days=7, status=None, username=None, site=None,
              taskid=None, reqid=None, limit=None, before_id=None):
    """List PanDA jobs with summary statistics and cursor-based pagination."""
    # An explicit limit is always honored. The default is 200, or the
    # complete population when scoped to a specific task.
    if limit is None:
        limit = 100000 if taskid else 200
    cutoff = timezone.now() - timedelta(days=days)
    where = ['"modificationtime" >= %s']
    params = [cutoff]

    if status:
        where.append('"jobstatus" = %s')
        params.append(status)
    if username:
        clause, vals = _effective_username_filter('produsername', username)
        where.append(clause)
        params.extend(vals)
    if site:
        clause, val = like_or_eq('computingsite', site)
        where.append(clause)
        params.append(val)
    if taskid:
        where.append('"jeditaskid" = %s')
        params.append(taskid)
    if reqid:
        where.append('"reqid" = %s')
        params.append(reqid)
    if before_id:
        where.append('"pandaid" < %s')
        params.append(before_id)

    conn = connections['panda']

    # Summary counts (without pagination cursor)
    if before_id:
        count_where = where[:-1]
        count_params = params[:-1]
    else:
        count_where = where
        count_params = params
    count_sql, count_full_params = build_count_query(count_where, count_params)

    summary = {}
    total = 0
    try:
        with conn.cursor() as cursor:
            cursor.execute(count_sql, count_full_params)
            for row in cursor.fetchall():
                summary[row[0]] = row[1]
                total += row[1]
    except Exception as e:
        logger.error(f"list_jobs count query failed: {e}")
        return {"error": str(e)}

    fetch_limit = limit + 1
    sql, full_params = build_union_query(
        LIST_FIELDS, where, params,
        order_by='"pandaid" DESC',
        limit=fetch_limit,
    )

    jobs = []
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, full_params)
            rows = cursor.fetchall()
            for row in rows[:limit]:
                jobs.append(row_to_dict(row, LIST_FIELDS))
    except Exception as e:
        logger.error(f"list_jobs query failed: {e}")
        return {"error": str(e)}

    has_more = len(rows) > limit
    next_before_id = jobs[-1]['pandaid'] if jobs and has_more else None

    # Annotate with destinationse from filestable4
    dest_map = _bulk_destinationse([j['pandaid'] for j in jobs])
    for j in jobs:
        j['destinationse'] = dest_map.get(j['pandaid'])
    _apply_effective_owners(jobs, 'produsername')

    return {
        "summary": summary,
        "total_in_window": total,
        "jobs": jobs,
        "count": len(jobs),
        "pagination": {
            "before_id": before_id,
            "has_more": has_more,
            "next_before_id": next_before_id,
            "limit": limit,
        },
        "filters": {
            "days": days,
            "status": status,
            "username": username,
            "site": site,
            "taskid": taskid,
            "reqid": reqid,
        },
    }


def diagnose_jobs(days=7, username=None, site=None, taskid=None,
                  reqid=None, error_component=None, limit=None, before_id=None,
                  execsite=None, ended_after=None, ended_before=None,
                  status=None, error_code=None):
    """Diagnose failed PanDA jobs with full error details."""
    # An explicit limit is always honored. The default is 500, or the
    # complete population when scoped to a specific task.
    if limit is None:
        limit = 100000 if taskid else 500
    cutoff = timezone.now() - timedelta(days=days)
    selected = [value for value in str(status or '').split(',') if value]
    if any(value not in FAULTY_STATUSES for value in selected):
        return {'error': 'Diagnostics accepts only terminal failure statuses'}
    where = ['"jobstatus" = ANY(%s)']
    params = [selected or list(FAULTY_STATUSES)]
    if ended_after is not None and ended_before is not None:
        where.extend(['"endtime" > %s', '"endtime" <= %s'])
        params.extend([ended_after, ended_before])
    else:
        where.append('"modificationtime" >= %s')
        params.append(cutoff)
    if execsite:
        where.append('"destinationsite" = %s')
        params.append(execsite)

    if username:
        clause, val = like_or_eq('produsername', username)
        where.append(clause)
        params.append(val)
    if site:
        sites = [value.strip() for value in site.split(',') if value.strip()]
        if len(sites) > 1:
            where.append('"computingsite" = ANY(%s)')
            params.append(sites)
        else:
            clause, val = like_or_eq('computingsite', site)
            where.append(clause)
            params.append(val)
    if taskid:
        where.append('"jeditaskid" = %s')
        params.append(taskid)
    if reqid:
        where.append('"reqid" = %s')
        params.append(reqid)
    if error_component:
        comp = next((c for c in ERROR_COMPONENTS if c['name'] == error_component), None)
        if comp:
            if error_code is not None:
                try:
                    value = int(error_code)
                except (TypeError, ValueError):
                    return {'error': 'Error code must be an integer'}
                where.append(f'"{comp["code"]}" = %s')
                params.append(value)
            else:
                where.append(f'"{comp["code"]}" != 0')
    if before_id:
        where.append('"pandaid" < %s')
        params.append(before_id)

    conn = connections['panda']

    # Build deduplicated field list
    seen = set()
    fields = []
    for f in LIST_FIELDS + [f for f in ERROR_FIELDS if f not in LIST_FIELDS] + DIAGNOSE_EXTRA_FIELDS:
        if f not in seen:
            seen.add(f)
            fields.append(f)

    fetch_limit = limit + 1
    sql, full_params = build_union_query(
        fields, where, params,
        order_by='"pandaid" DESC',
        limit=fetch_limit,
    )

    jobs = []
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, full_params)
            rows = cursor.fetchall()
            for row in rows[:limit]:
                job = row_to_dict(row, fields)
                job['errors'] = extract_errors(job)
                jobs.append(job)
    except Exception as e:
        logger.error(f"diagnose_jobs query failed: {e}")
        return {"error": str(e)}

    has_more = len(rows) > limit
    next_before_id = jobs[-1]['pandaid'] if jobs and has_more else None

    # Annotate with destinationse from filestable4
    dest_map = _bulk_destinationse([j['pandaid'] for j in jobs])
    for j in jobs:
        j['destinationse'] = dest_map.get(j['pandaid'])

    # Error summary: count by component and top codes
    component_counts = {}
    code_counts = {}
    for job in jobs:
        for err in job['errors']:
            comp = err['component']
            component_counts[comp] = component_counts.get(comp, 0) + 1
            key = f"{comp}:{err['code']}"
            if key not in code_counts:
                code_counts[key] = {'component': comp, 'code': err['code'], 'count': 0, 'sample_diag': err['diag']}
            code_counts[key]['count'] += 1

    top_errors = sorted(code_counts.values(), key=lambda x: x['count'], reverse=True)[:20]

    return {
        "error_summary": {
            "total_faulty_jobs": len(jobs),
            "by_component": component_counts,
            "top_error_codes": top_errors,
        },
        "jobs": jobs,
        "count": len(jobs),
        "pagination": {
            "before_id": before_id,
            "has_more": has_more,
            "next_before_id": next_before_id,
            "limit": limit,
        },
        "filters": {
            "days": days,
            "username": username,
            "site": site,
            "taskid": taskid,
            "reqid": reqid,
            "error_component": error_component,
        },
    }


def _compute_failurerate(nfailed, nfinished):
    """Compute file-like failure rate from job-level counts.

    Useful because the native JEDI `failurerate` column is commonly NULL in
    this PanDA instance — the upstream post-processing that populates it
    isn't running for ePIC task types. Returns None when no jobs have
    reached a terminal success/fail state (avoids 0/0 noise).
    """
    denom = (nfailed or 0) + (nfinished or 0)
    if denom == 0:
        return None
    return round((nfailed or 0) / denom, 4)


def _compute_job_failurerate(counts):
    """The job-level failure rate of _get_task_job_counts' counts, an Event
    Service pass that finished with no event done (``nfinished_empty``)
    counted as failed: PanDA ends such a pass finished, and a job that
    produces no events has failed."""
    empty = counts.get('nfinished_empty') or 0
    return _compute_failurerate((counts['nfailed'] or 0) + empty,
                                (counts['nfinished'] or 0) - empty)


def _compute_avg_retries(nretries_finished, nfinished):
    """Average retries per successful job (0 = every job passed on its
    first attempt). Efficiency signal over the successes; complements the
    final-failure rate, which covers the permanent failures."""
    if not nfinished:
        return None
    return round((nretries_finished or 0) / nfinished, 2)


def _compute_progress(nactive, nfinished, nfailed):
    """Integer-percent progress derived from job-level counts.

    Substitute for the native JEDI `progress` column, which is NULL here for
    the same reason as `failurerate`. Semantics: fraction of known jobs that
    have reached a terminal state (finished or failed), as an integer %.
    Returns None when there are no known jobs yet.
    """
    total = (nactive or 0) + (nfinished or 0) + (nfailed or 0)
    if total == 0:
        return None
    return round(100 * ((nfinished or 0) + (nfailed or 0)) / total)


def _get_task_job_counts(jeditaskids):
    """Return per-task job counts:
    {jeditaskid: {nactive, nfinished, nfailed, nrunning, nretries,
    nfinalfailed, nfilesfinished, maxattempt}}.

    Aggregates over jobsactive4 + jobsarchived4 bucketed by JOB_STATUS_CATEGORIES.
    Cancelled and closed are deliberately not reported — alarms surface what
    operators don't know. Missing tasks get zero counts across all keys.

    Extras beyond JOB_STATUS_CATEGORIES:
    - nrunning: count of job records with jobstatus='running' (subset of nactive).
    - nretries: retries of failures: job records with attemptnr > 1, less
      the closed records. Every retry creates a new job record, and so
      does every reissue of a closed job (JEDI closes a job whose
      activation expired unrun and issues it again with the attempt
      bumped); each closed record has exactly one successor, so
      subtracting the closed records leaves the attempts that followed a
      failure. On Perlmutter in 2026-09 a task showed 56,000 "retries"
      against 890 failures before this (Sakib, 9/20). A task aborted with
      closed jobs never reissued undercounts, clamped at zero.
    - nfinalfailed: count of input files that exhausted their retry budget,
      from JEDI's file-level accounting (jedi_datasets.nfilesfailed on the
      master input datasets). These are final failures — no attempt remains.
      Distinguishes true failures from transient-fail-then-retry-succeeds,
      which matters for alarms. Job records cannot express this: JEDI sets
      each job record's maxattempt equal to its own attemptnr (the column is
      a legacy server-side-retry field), so any job-record predicate on
      attemptnr/maxattempt counts every failed record.
    - nfilesfinished: finished input files from the same file-level
      accounting — the denominator partner for nfinalfailed.
    - nfinished_empty: finished job records of Event Service passes that
      credited no event (jobsubstatus fg_stumble, set by the server's
      fine-grained accounting), a subset of nfinished; the job-level
      failure rate counts them failed (_compute_job_failurerate).
    - nretries_finished: sum of (attemptnr - 1) over finished job records —
      the retries consumed by the successes. Divided by nfinished it gives
      the average retries per successful job (0 = first-attempt pass), the
      efficiency signal requested by Rahman 2026-07-25.
    - maxattempt: maximum job-level maxattempt currently seen for the task
      (equals the highest attempt number seen, per the JEDI convention above).
    """
    zero_counts = {'nactive': 0, 'nfinished': 0, 'nfailed': 0,
                   'nrunning': 0, 'nretries': 0, 'nfinalfailed': 0,
                   'nfilesfinished': 0, 'nretries_finished': 0,
                   'nfinished_empty': 0, 'maxattempt': None}
    if not jeditaskids:
        return {}

    # Build flat {status: category} lookup once
    status_to_cat = {}
    for cat, statuses in JOB_STATUS_CATEGORIES.items():
        for s in statuses:
            status_to_cat[s] = cat

    placeholders = ','.join(['%s'] * len(jeditaskids))
    sql = f"""
        SELECT "jeditaskid", "jobstatus",
               COUNT(*) AS n,
               SUM(CASE WHEN "attemptnr" > 1 THEN 1 ELSE 0 END) AS nretries_part,
               SUM(COALESCE("attemptnr", 1) - 1) AS retries_sum_part,
               MAX(COALESCE("maxattempt", 3)) AS maxattempt_part,
               SUM(CASE WHEN "jobsubstatus" = 'fg_stumble' THEN 1 ELSE 0 END) AS empty_part
        FROM (
            SELECT "jeditaskid", "jobstatus", "attemptnr", "maxattempt", "jobsubstatus"
                FROM "{PANDA_SCHEMA}"."jobsactive4"
                WHERE "jeditaskid" IN ({placeholders})
            UNION ALL
            SELECT "jeditaskid", "jobstatus", "attemptnr", "maxattempt", "jobsubstatus"
                FROM "{PANDA_SCHEMA}"."jobsarchived4"
                WHERE "jeditaskid" IN ({placeholders})
        ) combined
        GROUP BY "jeditaskid", "jobstatus"
    """
    params = list(jeditaskids) + list(jeditaskids)

    counts = {tid: dict(zero_counts) for tid in jeditaskids}
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(sql, params)
            for (tid, jobstatus, n, nretries_part, retries_sum_part, maxattempt_part,
                 empty_part) in cursor.fetchall():
                cat = status_to_cat.get(jobstatus)
                if cat is not None:
                    counts[tid][f'n{cat}'] += n
                # else: cancelled, closed, unknown — skipped by design
                if jobstatus == 'running':
                    counts[tid]['nrunning'] += n
                counts[tid]['nretries'] += nretries_part or 0
                if jobstatus == 'closed':
                    counts[tid]['nclosed'] = counts[tid].get('nclosed', 0) + n
                if cat == 'finished':
                    counts[tid]['nretries_finished'] += retries_sum_part or 0
                    counts[tid]['nfinished_empty'] += empty_part or 0
                if maxattempt_part is not None:
                    current = counts[tid].get('maxattempt')
                    counts[tid]['maxattempt'] = max(
                        current or 0,
                        maxattempt_part,
                    )
    except Exception as e:
        logger.error(f"_get_task_job_counts failed: {e}")
        # On failure, return zeros so caller still gets a consistent shape.
    for tid in counts:
        # Reissues of closed jobs are not retries (docstring, nretries).
        counts[tid]['nretries'] = max(
            0, counts[tid]['nretries'] - counts[tid].pop('nclosed', 0))

    # Final-failure accounting comes from JEDI's file-level bookkeeping on
    # the master input datasets, not from job records (see docstring).
    files_sql = f"""
        SELECT "jeditaskid",
               SUM(COALESCE("nfilesfailed", 0)) AS nfilesfailed,
               SUM(COALESCE("nfilesfinished", 0)) AS nfilesfinished
        FROM "{PANDA_SCHEMA}"."jedi_datasets"
        WHERE "jeditaskid" IN ({placeholders})
          AND "masterid" IS NULL
          AND "type" IN ('input', 'pseudo_input')
        GROUP BY "jeditaskid"
    """
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(files_sql, list(jeditaskids))
            for tid, nfilesfailed, nfilesfinished in cursor.fetchall():
                counts[tid]['nfinalfailed'] = int(nfilesfailed or 0)
                counts[tid]['nfilesfinished'] = int(nfilesfinished or 0)
    except Exception as e:
        logger.error(f"_get_task_job_counts file-level query failed: {e}")
    return counts


def list_tasks(days=7, status=None, username=None, taskname=None,
               reqid=None, workinggroup=None, taskid=None,
               processingtype=None, limit=25, before_id=None):
    """List JEDI tasks with summary statistics and cursor-based pagination.

    Each task dict is augmented with per-task job counts (nactive, nfinished,
    nfailed) via _get_task_job_counts. See JOB_STATUS_CATEGORIES in
    constants.py for the bucketing; cancelled and closed are excluded.
    """
    cutoff = timezone.now() - timedelta(days=days)
    where = ['COALESCE("modificationtime", "creationdate") >= %s']
    params = [cutoff]

    # Exclude stale non-terminal tasks (created >60 days ago, still pending)
    _stale = _stale_task_filter()
    where.append(_stale['clause'])
    params.extend(_stale['params'])

    if status:
        where.append('"status" = %s')
        params.append(status)
    if username:
        clause, vals = _effective_username_filter('username', username)
        where.append(clause)
        params.extend(vals)
    if taskname:
        # Substring match by default: task names are long composed strings
        # and a caller-supplied fragment (e.g. a campaign name) should hit.
        # Caller-supplied % wildcards are honored as given.
        where.append('"taskname" LIKE %s')
        params.append(taskname if '%' in taskname else f'%{taskname}%')
    if reqid:
        where.append('"reqid" = %s')
        params.append(reqid)
    if workinggroup:
        where.append('"workinggroup" = %s')
        params.append(workinggroup)
    if taskid:
        where.append('"jeditaskid" = %s')
        params.append(taskid)
    if processingtype:
        if processingtype == '__blank__':
            where.append('("processingtype" IS NULL OR "processingtype" = %s)')
            params.append('')
        else:
            clause, val = like_or_eq('processingtype', processingtype)
            where.append(clause)
            params.append(val)
    if before_id:
        where.append('"jeditaskid" < %s')
        params.append(before_id)

    conn = connections['panda']

    # Summary counts (without pagination cursor)
    # Remove the before_id clause and its param (always the last pair if present)
    if before_id:
        count_where = where[:-1]
        count_params = params[:-1]
    else:
        count_where = where
        count_params = params
    count_sql, count_full_params = build_task_count_query(count_where, count_params)

    summary = {}
    total = 0
    try:
        with conn.cursor() as cursor:
            cursor.execute(count_sql, count_full_params)
            for row in cursor.fetchall():
                summary[row[0]] = row[1]
                total += row[1]
    except Exception as e:
        logger.error(f"list_tasks count query failed: {e}")
        return {"error": str(e)}

    fetch_limit = limit + 1
    sql, full_params = build_task_query(
        TASK_LIST_FIELDS, where, params,
        order_by='"jeditaskid" DESC',
        limit=fetch_limit,
    )

    tasks = []
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, full_params)
            rows = cursor.fetchall()
            for row in rows[:limit]:
                tasks.append(row_to_dict(row, TASK_LIST_FIELDS))
    except Exception as e:
        logger.error(f"list_tasks query failed: {e}")
        return {"error": str(e)}

    # Per-task job counts (nactive, nfinished, nfailed, nrunning, nretries,
    # nfinalfailed, nfilesfinished) — two extra queries. computed_failurerate
    # (all failed job records) and computed_finalfailurerate (retry-exhausted
    # input files / terminal input files, JEDI file-level accounting) serve
    # as usable substitutes for the native JEDI failurerate column, which is
    # NULL in this deployment. Alarms use the final-failure rate.
    zero = {'nactive': 0, 'nfinished': 0, 'nfailed': 0, 'nrunning': 0,
            'nretries': 0, 'nfinalfailed': 0, 'nfilesfinished': 0,
            'nretries_finished': 0, 'nfinished_empty': 0}
    job_counts = _get_task_job_counts([t['jeditaskid'] for t in tasks])
    for t in tasks:
        c = job_counts.get(t['jeditaskid'], dict(zero))
        t.update(c)
        t['computed_failurerate'] = _compute_job_failurerate(c)
        t['computed_finalfailurerate'] = _compute_failurerate(c['nfinalfailed'], c['nfilesfinished'])
        t['computed_progress'] = _compute_progress(c['nactive'], c['nfinished'], c['nfailed'])
        t['avg_retries_success'] = _compute_avg_retries(
            c.get('nretries_finished'), c['nfinished'])
    _apply_effective_owners(tasks, 'username')
    _apply_processing_type_display(tasks)

    has_more = len(rows) > limit
    next_before_id = tasks[-1]['jeditaskid'] if tasks and has_more else None

    return {
        "summary": summary,
        "total_in_window": total,
        "tasks": tasks,
        "count": len(tasks),
        "pagination": {
            "before_id": before_id,
            "has_more": has_more,
            "next_before_id": next_before_id,
            "limit": limit,
        },
        "filters": {
            "days": days,
            "status": status,
            "username": username,
            "taskname": taskname,
            "reqid": reqid,
            "workinggroup": workinggroup,
            "taskid": taskid,
        },
    }


def _error_distribution_views(site_task_counts):
    """Normalize one error pattern's task/site correlations for MCP output."""
    if isinstance(site_task_counts, str):
        site_task_counts = json.loads(site_task_counts)
    normalized = []
    site_totals = {}
    task_totals = {}
    representative_pandaids = []
    for item in site_task_counts or []:
        distribution = dict(item)
        distribution_count = int(distribution.get('count') or 0)
        distribution['count'] = distribution_count
        distribution_site = distribution.get('site') or ''
        distribution_task = distribution.get('taskid')
        site_totals[distribution_site] = (
            site_totals.get(distribution_site, 0) + distribution_count)
        task_totals[distribution_task] = (
            task_totals.get(distribution_task, 0) + distribution_count)
        representative = distribution.get('representative_pandaid')
        if representative and representative not in representative_pandaids:
            representative_pandaids.append(representative)
        normalized.append(distribution)
    site_counts = [
        {'site': distribution_site, 'count': count}
        for distribution_site, count in sorted(
            site_totals.items(), key=lambda item: (-item[1], item[0]))
    ]
    task_counts = [
        {'taskid': distribution_task, 'count': count}
        for distribution_task, count in sorted(
            task_totals.items(), key=lambda item: (-item[1], str(item[0])))
    ]
    return {
        'site_counts': site_counts,
        'task_counts': task_counts,
        'site_task_counts': normalized,
        'representative_pandaids': representative_pandaids,
        'multi_site': len(site_counts) > 1,
    }


def _declared_failures(conn, time_filter, time_params, dest_join, destse_params,
                       extra_params, filters, status_filter, status_params,
                       window_after, window_before):
    """The faulty jobs of the summary's population that ended inside a
    declared downtime of their queue, or the pilot's cache lag after it,
    counted per declaration (monitor_app/declared.py windows_between).
    Returns ``{'count': n, 'windows': [{queue, line, count}]}``; an
    empty block when nothing was declared in the window, None when the
    read failed (logged)."""
    from ..declared import windows_between
    try:
        spans = windows_between(window_after, window_before, kind='queue')
    except Exception as e:                                    # noqa: BLE001
        logger.error(f"declared failures: windows read failed: {e}")
        return None
    if not spans:
        return {'count': 0, 'windows': []}
    windows, count = [], 0
    for queue, start, stop, line in spans:
        span_filter = 'j."computingsite" = %s AND j."endtime" >= %s'
        span_params = [queue, start]
        if stop is not None:
            span_filter += ' AND j."endtime" < %s'
            span_params.append(stop)
        parts, params = [], []
        for table in ['jobsactive4', 'jobsarchived4']:
            parts.append(f"""
                SELECT COUNT(*)
                FROM "{PANDA_SCHEMA}"."{table}" j
                {dest_join}
                WHERE {time_filter}
                  AND {status_filter}
                  AND {span_filter}
                  {filters}
            """)
            params.extend(destse_params + time_params + status_params + span_params + extra_params)
        try:
            with conn.cursor() as cursor:
                cursor.execute(' UNION ALL '.join(parts), params)
                n = sum(int(r[0] or 0) for r in cursor.fetchall())
        except Exception as e:                                # noqa: BLE001
            logger.error(f"declared failures count failed for {queue}: {e}")
            return None
        if n:
            windows.append({'queue': queue, 'line': line, 'count': n,
                            'start': start.isoformat(timespec='seconds'),
                            'stop': stop.isoformat(timespec='seconds') if stop else None})
            count += n
    return {'count': count, 'windows': windows}


def error_summary(days=10, username=None, site=None, destinationse=None,
                  taskid=None, error_source=None, limit=20,
                  ended_after=None, ended_before=None, status=None,
                  classified=False, execsite=None):
    """Aggregate error summary across failed PanDA jobs, ranked by frequency."""
    # When scoped to a specific task, return all error patterns
    if taskid:
        limit = 10000
    conn = connections['panda']
    if ended_after is not None and ended_before is not None:
        time_filter = 'j."endtime" > %s AND j."endtime" <= %s'
        time_params = [ended_after, ended_before]
    else:
        time_filter = 'j."modificationtime" >= %s'
        time_params = [timezone.now() - timedelta(days=days)]
    faulty_statuses = ('failed', 'cancelled', 'closed')
    # status accepts one terminal state or a CSV selection. The
    # summary always reports the per-status totals of the unrestricted
    # population alongside (status_counts), so an excluded flood —
    # e.g. a closed-job kill storm — stays visible in its count.
    status_list = [s for s in str(status or '').split(',') if s]
    unknown = [s for s in status_list if s not in faulty_statuses]
    if unknown:
        return {'error': f"status must be among {faulty_statuses}, "
                         f"got {unknown}"}
    if status_list:
        placeholders = ', '.join(['%s'] * len(status_list))
        status_filter = f'j."jobstatus" IN ({placeholders})'
        status_params = list(status_list)
    else:
        status_filter = "j.\"jobstatus\" IN ('failed','cancelled','closed')"
        status_params = []

    extra_params = []
    filters = ''

    if username:
        if '%' in username:
            filters += ' AND "produsername" LIKE %s'
        else:
            filters += ' AND "produsername" = %s'
        extra_params.append(username)
    if site:
        sites = [value.strip() for value in site.split(',') if value.strip()]
        if len(sites) > 1:
            placeholders = ', '.join(['%s'] * len(sites))
            filters += f' AND "computingsite" IN ({placeholders})'
            extra_params.extend(sites)
        elif '%' in site:
            filters += ' AND "computingsite" LIKE %s'
            extra_params.append(site)
        else:
            filters += ' AND "computingsite" = %s'
            extra_params.append(site)
    if execsite:
        filters += ' AND "destinationsite" = %s'
        extra_params.append(execsite)
    destse_filter = ''
    destse_params = []
    if destinationse:
        if '%' in destinationse:
            destse_filter = ' AND f."destinationse" LIKE %s'
        else:
            destse_filter = ' AND f."destinationse" = %s'
        destse_params.append(destinationse)
    if taskid:
        # One id or a CSV list: the errors view's task filter and the
        # task-page links both land here.
        try:
            taskids = [int(t) for t in str(taskid).split(',')
                       if str(t).strip()]
        except (TypeError, ValueError):
            return {'error': f"taskid must be an id or CSV of ids, "
                             f"got {taskid!r}"}
        if taskids:
            placeholders = ', '.join(['%s'] * len(taskids))
            filters += f' AND "jeditaskid" IN ({placeholders})'
            extra_params.extend(taskids)

    components_to_query = ERROR_COMPONENTS
    if error_source:
        components_to_query = [c for c in ERROR_COMPONENTS if c['name'] == error_source]
        if not components_to_query:
            return {"error": f"Unknown error_source '{error_source}'. Valid: {[c['name'] for c in ERROR_COMPONENTS]}"}
        if classified:
            selected_index = next(
                i for i, component in enumerate(ERROR_COMPONENTS)
                if component['name'] == error_source)
            for component in ERROR_COMPONENTS[:selected_index]:
                filters += (
                    f' AND COALESCE("{component["code"]}", 0) <= 0')

    # One window scan per jobs table: the seven error components unpivot
    # through a LATERAL VALUES row set instead of seven separate UNION
    # branches per table. The filestable4 join — a DISTINCT over a table
    # with several rows per job — runs only when a destination filter is
    # actually requested; the unfiltered summary never touches it.
    values_rows = ', '.join(
        f"('{comp['name']}', j.\"{comp['code']}\", j.\"{comp['diag']}\")"
        for comp in components_to_query)
    if destinationse:
        dest_join = f"""
                JOIN (
                    SELECT DISTINCT "pandaid", "destinationse"
                    FROM "{PANDA_SCHEMA}"."filestable4"
                    WHERE "destinationse" IS NOT NULL
                ) f ON f."pandaid" = j."pandaid" {destse_filter}"""
        dest_select = 'f."destinationse"'
    else:
        dest_join = ''
        dest_select = 'NULL as "destinationse"'

    parts = []
    all_params = []
    for table in ['jobsactive4', 'jobsarchived4']:
        parts.append(f"""
            SELECT e.error_source,
                   e.error_code,
                   e.error_diag,
                   j."pandaid",
                   j."jeditaskid",
                   j."produsername",
                   j."computingsite",
                   j."starttime",
                   j."endtime",
                   j."transexitcode",
                   {dest_select}
            FROM "{PANDA_SCHEMA}"."{table}" j
            {dest_join}
            CROSS JOIN LATERAL (
                VALUES {values_rows}
            ) AS e(error_source, error_code, error_diag)
            WHERE {time_filter}
              AND {status_filter}
              AND e.error_code IS NOT NULL
              AND e.error_code != 0
              {filters}
        """)
        all_params.extend(destse_params + time_params + status_params
                          + extra_params)

    union_sql = ' UNION ALL '.join(parts)
    sql = f"""
        WITH errs AS ({union_sql}),
        pattern_totals AS (
            SELECT error_source, error_code,
                   COALESCE(LEFT(regexp_replace(
                       error_diag, '[0-9]+', '#', 'g'), 256), '')
                       as diag_pattern,
                   MIN(COALESCE(LEFT(error_diag, 256), '')) as error_diag,
                   COUNT(*) as count,
                   COUNT(DISTINCT jeditaskid) as task_count,
                   array_agg(DISTINCT produsername) as users,
                   array_agg(DISTINCT computingsite) as sites,
                   array_agg(DISTINCT destinationse) as destination_sites,
                   AVG(EXTRACT(EPOCH FROM (endtime - starttime)))
                       FILTER (WHERE starttime IS NOT NULL
                                 AND endtime IS NOT NULL
                                 AND endtime >= starttime)
                       as avg_seconds_to_error,
                   COUNT(*) FILTER (WHERE starttime IS NULL)
                       as never_started_count
            FROM errs
            GROUP BY error_source, error_code, 3
            ORDER BY count DESC
            LIMIT %s
        ),
        site_task_distribution AS (
            SELECT p.diag_pattern,
                   e.error_source, e.error_code,
                   e.computingsite, e.jeditaskid,
                   COUNT(*) as count,
                   MAX(e.pandaid) as representative_pandaid
            FROM errs e
            JOIN pattern_totals p
              ON p.error_source = e.error_source
             AND p.error_code = e.error_code
             AND p.diag_pattern = COALESCE(LEFT(regexp_replace(
                     e.error_diag, '[0-9]+', '#', 'g'), 256), '')
            GROUP BY p.diag_pattern, e.error_source, e.error_code,
                     e.computingsite, e.jeditaskid
        ),
        exit_modes AS (
            SELECT p.diag_pattern, e.error_source, e.error_code,
                   COALESCE(e.transexitcode, '') AS exitcode,
                   COUNT(*) AS n,
                   MAX(e.pandaid) AS rep
            FROM errs e
            JOIN pattern_totals p
              ON p.error_source = e.error_source
             AND p.error_code = e.error_code
             AND p.diag_pattern = COALESCE(LEFT(regexp_replace(
                     e.error_diag, '[0-9]+', '#', 'g'), 256), '')
            GROUP BY 1, 2, 3, 4
        )
        SELECT p.error_source, p.error_code, p.error_diag,
               p.count, p.task_count, p.users, p.sites,
               p.destination_sites, p.avg_seconds_to_error,
               p.never_started_count,
               COALESCE((
                   SELECT jsonb_agg(
                       jsonb_build_object(
                           'site', d.computingsite,
                           'taskid', d.jeditaskid,
                           'count', d.count,
                           'representative_pandaid',
                               d.representative_pandaid
                       )
                       ORDER BY d.count DESC, d.computingsite, d.jeditaskid
                   )
                   FROM site_task_distribution d
                   WHERE d.error_source = p.error_source
                     AND d.error_code = p.error_code
                     AND d.diag_pattern = p.diag_pattern
               ), '[]'::jsonb) as site_task_counts,
               COALESCE((
                   SELECT jsonb_object_agg(
                       x.exitcode,
                       jsonb_build_object('n', x.n, 'rep', x.rep))
                   FROM exit_modes x
                   WHERE x.error_source = p.error_source
                     AND x.error_code = p.error_code
                     AND x.diag_pattern = p.diag_pattern
                     AND x.exitcode != ''
               ), '{{}}'::jsonb) as exit_counts
        FROM pattern_totals p
        ORDER BY p.count DESC
    """
    all_params.append(limit)

    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, all_params)
            rows = cursor.fetchall()
    except Exception as e:
        logger.error(f"error_summary query failed: {e}")
        return {"error": str(e)}

    # Terminal-state totals of the same population WITHOUT the status
    # restriction: the filter chips self-discover from these — a
    # status appears exactly when the window holds it, with its count.
    any_nonzero = ' OR '.join(
        f'COALESCE(j."{c["code"]}", 0) != 0' for c in components_to_query)
    count_parts = []
    count_params = []
    for table in ['jobsactive4', 'jobsarchived4']:
        count_parts.append(f"""
            SELECT j."jobstatus", j."jeditaskid", COUNT(*)
            FROM "{PANDA_SCHEMA}"."{table}" j
            {dest_join}
            WHERE {time_filter}
              AND j."jobstatus" IN ('failed','cancelled','closed')
              AND ({any_nonzero})
              {filters}
            GROUP BY 1, 2
        """)
        count_params.extend(destse_params + time_params + extra_params)
    status_counts = {}
    task_counts = {}
    try:
        with conn.cursor() as cursor:
            cursor.execute(' UNION ALL '.join(count_parts), count_params)
            for job_status, job_taskid, job_count in cursor.fetchall():
                if job_taskid and (not status_list or job_status in status_list):
                    task_counts[int(job_taskid)] = task_counts.get(int(job_taskid), 0) + int(job_count or 0)
                status_counts[str(job_status)] = (
                    status_counts.get(str(job_status)) or 0
                ) + int(job_count or 0)
    except Exception as e:
        logger.error(f"error_summary status counts failed: {e}")
        return {"error": str(e)}

    # The failures that fell under a declared downtime of their queue
    # (or the pilot's cache lag after it), per declaration, under the
    # same filters and status selection: the declaration is their
    # reading (swf-epicprod CONTINUOUS_PRODUCTION.md, Declared
    # downtime). A failed read logs and the block is absent, never a
    # failed summary.
    declared = _declared_failures(
        conn, time_filter, time_params, dest_join, destse_params,
        extra_params, filters, status_filter, status_params,
        ended_after or (timezone.now() - timedelta(days=days)), ended_before)

    errors = []
    total = 0
    for row in rows:
        distribution_views = _error_distribution_views(row[10])
        entry = {
            'error_source': row[0],
            'error_code': row[1],
            'error_diag': row[2] or '',
            'count': row[3],
            'task_count': row[4],
            'users': row[5],
            'sites': row[6],
            'destination_sites': row[7],
            # Mean start-to-end interval of the failed jobs — how long a
            # job typically ran before this error ended it. Jobs that
            # never started (no starttime) are counted separately, not
            # averaged in as zero.
            'avg_seconds_to_error': (round(float(row[8]), 1)
                                     if row[8] is not None else None),
            'never_started_count': row[9] or 0,
            'exit_counts': _exit_counts_of(row[11]),
            'attribution_guidance': (
                'computingsite is the execution location, not causal '
                'attribution; inspect a representative_pandaid with '
                'panda_study_job before assigning cause.'
            ),
        }
        entry.update(distribution_views)
        total += row[3]
        errors.append(entry)

    # The correction root (docs/ERROR_ATTRIBUTION.md): entries whose
    # label a rule marks unreliable gain the corrected reading; the
    # original label stays in place beneath it.
    apply_to_summary(errors)

    return {
        "total_errors": total,
        "errors": errors,
        "count": len(errors),
        # Per terminal state, the window's totals with no status
        # restriction applied — the basis of the status filter chips,
        # and the visibility of whatever the filter excludes.
        "status_counts": status_counts,
        "task_counts": [{"taskid": task, "count": count}
                        for task, count in sorted(task_counts.items(),
                                                  key=lambda item: (-item[1], item[0]))],
        # The failures under a declared downtime, per declaration.
        "declared": declared,
        "filters": {
            "days": days,
            "username": username,
            "site": site,
            "execsite": execsite,
            "taskid": taskid,
            "error_source": error_source,
            "status": ','.join(status_list) if status_list else None,
        },
    }


def get_activity(days=1, username=None, site=None, workinggroup=None):
    """Pre-digested overview of PanDA activity — aggregate counts only.

    Closed jobs are in none of the job counts: a closed job never ran,
    JEDI disposed of it for workflow reasons (a task reassigned, unstarted
    jobs regenerated) and the work comes back as new jobs, so the count
    tells a user nothing and, at 169k on one reassignment, drowns
    everything else. Their number is reported apart as
    ``jobs.closed_not_counted``; the jobs list shows them on request
    (status=closed)."""
    cutoff = timezone.now() - timedelta(days=days)
    conn = connections['panda']

    # ── Job filters ──
    job_where = '"modificationtime" >= %s'
    job_params = [cutoff]
    job_filters = ''

    if username:
        clause, vals = _effective_username_filter('produsername', username)
        job_filters += f' AND {clause}'
        job_params.extend(vals)
    if site:
        if '%' in site:
            job_filters += ' AND "computingsite" LIKE %s'
        else:
            job_filters += ' AND "computingsite" = %s'
        job_params.append(site)

    base_job_where = f'{job_where}{job_filters}'

    def _job_agg(group_col):
        sql = f"""
            SELECT "jobstatus", "{group_col}", COUNT(*) FROM (
                SELECT "jobstatus", "{group_col}"
                FROM "{PANDA_SCHEMA}"."jobsactive4"
                WHERE {base_job_where}
                UNION ALL
                SELECT "jobstatus", "{group_col}"
                FROM "{PANDA_SCHEMA}"."jobsarchived4"
                WHERE {base_job_where}
            ) combined
            GROUP BY "jobstatus", "{group_col}"
            ORDER BY COUNT(*) DESC
        """
        full_params = job_params + job_params
        with conn.cursor() as cursor:
            cursor.execute(sql, full_params)
            return cursor.fetchall()

    try:
        status_sql = f"""
            SELECT "jobstatus", COUNT(*) FROM (
                SELECT "jobstatus" FROM "{PANDA_SCHEMA}"."jobsactive4"
                WHERE {base_job_where}
                UNION ALL
                SELECT "jobstatus" FROM "{PANDA_SCHEMA}"."jobsarchived4"
                WHERE {base_job_where}
            ) combined
            GROUP BY "jobstatus"
            ORDER BY COUNT(*) DESC
        """
        with conn.cursor() as cursor:
            cursor.execute(status_sql, job_params + job_params)
            job_by_status = {row[0]: row[1] for row in cursor.fetchall()}

        closed_not_counted = job_by_status.pop('closed', 0)
        job_total = sum(job_by_status.values())

        job_user_sql = f"""
            SELECT "jobstatus", "produsername", "jeditaskid", COUNT(*)
            FROM (
                SELECT "jobstatus", "produsername", "jeditaskid"
                FROM "{PANDA_SCHEMA}"."jobsactive4" WHERE {base_job_where}
                UNION ALL
                SELECT "jobstatus", "produsername", "jeditaskid"
                FROM "{PANDA_SCHEMA}"."jobsarchived4" WHERE {base_job_where}
            ) combined
            GROUP BY "jobstatus", "produsername", "jeditaskid"
        """
        with conn.cursor() as cursor:
            cursor.execute(job_user_sql, job_params + job_params)
            job_user_rows = cursor.fetchall()

        job_owner_map = _pcs_owner_map([row[2] for row in job_user_rows])
        user_map = {}
        for status_val, user_val, jeditaskid, count in job_user_rows:
            if status_val == 'closed':
                continue
            user_val = job_owner_map.get(jeditaskid) or _canonical_user(user_val)
            if user_val not in user_map:
                user_map[user_val] = {'user': user_val, 'total': 0}
            user_map[user_val][status_val] = user_map[user_val].get(status_val, 0) + count
            user_map[user_val]['total'] += count
        by_user = sorted(user_map.values(), key=lambda x: x['total'], reverse=True)

        site_rows = _job_agg('computingsite')
        site_map = {}
        for status_val, site_val, count in site_rows:
            if status_val == 'closed':
                continue
            if site_val not in site_map:
                site_map[site_val] = {'site': site_val, 'total': 0}
            site_map[site_val][status_val] = count
            site_map[site_val]['total'] += count
        by_site = sorted(site_map.values(), key=lambda x: x['total'], reverse=True)

    except Exception as e:
        logger.error(f"get_activity job queries failed: {e}")
        return {"error": str(e)}

    # ── Task aggregation ──
    task_where = ['COALESCE("modificationtime", "creationdate") >= %s']
    task_params = [cutoff]

    _stale = _stale_task_filter()
    task_where.append(_stale['clause'])
    task_params.extend(_stale['params'])

    if username:
        clause, vals = _effective_username_filter('username', username)
        task_where.append(clause)
        task_params.extend(vals)
    if workinggroup:
        task_where.append('"workinggroup" = %s')
        task_params.append(workinggroup)

    task_where_sql = ' AND '.join(task_where)

    try:
        task_status_sql = f"""
            SELECT "status", COUNT(*)
            FROM "{PANDA_SCHEMA}"."jedi_tasks"
            WHERE {task_where_sql}
            GROUP BY "status"
            ORDER BY COUNT(*) DESC
        """
        with conn.cursor() as cursor:
            cursor.execute(task_status_sql, task_params)
            task_by_status = {row[0]: row[1] for row in cursor.fetchall()}

        task_total = sum(task_by_status.values())

        task_type_sql = f"""
            SELECT COALESCE("processingtype", ''), COUNT(*)
            FROM "{PANDA_SCHEMA}"."jedi_tasks"
            WHERE {task_where_sql}
            GROUP BY COALESCE("processingtype", '')
            ORDER BY COUNT(*) DESC
        """
        with conn.cursor() as cursor:
            cursor.execute(task_type_sql, task_params)
            task_by_type = [
                {
                    'type': label,
                    'count': count,
                    'is_test': 'test' in label.lower(),
                    'filter_value': filter_value,
                }
                for label, count, filter_value
                in _aggregate_processing_type_counts(cursor.fetchall())
            ]

        task_user_sql = f"""
            SELECT "status", "username", "jeditaskid"
            FROM "{PANDA_SCHEMA}"."jedi_tasks"
            WHERE {task_where_sql}
        """
        with conn.cursor() as cursor:
            cursor.execute(task_user_sql, task_params)
            task_user_rows = cursor.fetchall()

        task_owner_map = _pcs_owner_map([row[2] for row in task_user_rows])
        task_user_map = {}
        for status_val, user_val, jeditaskid in task_user_rows:
            user_val = task_owner_map.get(jeditaskid) or _canonical_user(user_val)
            if user_val not in task_user_map:
                task_user_map[user_val] = {'user': user_val, 'total': 0}
            task_user_map[user_val][status_val] = task_user_map[user_val].get(status_val, 0) + 1
            task_user_map[user_val]['total'] += 1
        task_by_user = sorted(task_user_map.values(), key=lambda x: x['total'], reverse=True)

    except Exception as e:
        logger.error(f"get_activity task queries failed: {e}")
        return {"error": str(e)}

    return {
        "jobs": {
            "total": job_total,
            "by_status": job_by_status,
            "by_user": by_user,
            "by_site": by_site,
            # Never-run jobs JEDI disposed of, outside every count above;
            # a large number here is a question for the task record (why
            # were so many jobs made that ended closed), not activity.
            "closed_not_counted": closed_not_counted,
        },
        "tasks": {
            "total": task_total,
            "by_status": task_by_status,
            "by_type": task_by_type,
            "by_user": task_by_user,
        },
        "filters": {
            "days": days,
            "username": username,
            "site": site,
            "workinggroup": workinggroup,
        },
    }


QUEUE_SUMMARY_FIELDS = [
    'status', 'state', 'vo_name', 'resource_type', 'type', 'capability',
    'corepower', 'atlas_site', 'region', 'country', 'tier', 'cloud',
    'container_type', 'pilot_version', 'maxrss', 'maxtime', 'maxwdir',
    # Event Service: std never receives a new consumer for unprocessed
    # ranges; all or es does (panda-server job_complex_module.py).
    'jobseed',
]


def list_queues(vo=None, status=None, state=None, search=None):
    """List current PanDA queues from schedconfig_json with summary fields."""
    from swf_epicprod.regulation import RETIRED_QUEUES

    conn = connections['panda']
    where = []
    params = []

    retired = list(RETIRED_QUEUES)  # one reading of the live registry view
    if retired:
        placeholders = ', '.join(['%s'] * len(retired))
        where.append(f'"panda_queue" NOT IN ({placeholders})')
        params.extend(retired)

    if vo:
        where.append(""""data"->>'vo_name' = %s""")
        params.append(vo)
    if status:
        where.append(""""data"->>'status' = %s""")
        params.append(status)
    if state:
        where.append(""""data"->>'state' = %s""")
        params.append(state)
    if search:
        where.append(""""panda_queue" ILIKE %s""")
        params.append(f'%{search}%')

    where_sql = (' WHERE ' + ' AND '.join(where)) if where else ''

    sql = f"""
        SELECT "panda_queue", "data", "last_update"
        FROM "{PANDA_SCHEMA}"."schedconfig_json"
        {where_sql}
        ORDER BY "panda_queue"
    """

    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, params)
            rows = cursor.fetchall()
    except Exception as e:
        logger.error(f"list_queues failed: {e}")
        return {"error": str(e)}

    queues = []
    for row in rows:
        data = row[1] or {}
        summary = {'panda_queue': row[0]}
        for f in QUEUE_SUMMARY_FIELDS:
            val = data.get(f)
            if val is not None:
                summary[f] = val
        summary['last_update'] = row[2].isoformat() if row[2] else None
        queues.append(summary)

    return {
        "queues": queues,
        "count": len(queues),
        "filters": {"vo": vo, "status": status, "state": state, "search": search},
    }


def queue_last_use():
    """Most recent job activity per queue: max modificationtime across
    active and archived jobs. PanDA DB timestamps are naive UTC; returned
    values are UTC-aware datetimes keyed by queue name."""
    conn = connections['panda']
    sql = f"""
        SELECT "computingsite", MAX("modificationtime")
        FROM (
            SELECT "computingsite", "modificationtime"
            FROM "{PANDA_SCHEMA}"."jobsactive4"
            UNION ALL
            SELECT "computingsite", "modificationtime"
            FROM "{PANDA_SCHEMA}"."jobsarchived4"
        ) jobs
        GROUP BY "computingsite"
    """
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql)
            rows = cursor.fetchall()
    except Exception as e:
        logger.error(f"queue_last_use failed: {e}")
        return {}
    return {row[0]: row[1].replace(tzinfo=dt_timezone.utc)
            for row in rows if row[1] is not None}


# The payload's landing-decline exit code (swf-epicprod
# docs/EPICPROD_PAYLOAD.md, Exit codes): the worker could not reach the
# Rucio server or the input door in the job's first seconds, so the
# payload started nothing. PanDA keeps the code on every job as
# transexitcode, which makes declines countable per queue with no log read.
LANDING_DECLINE_EXIT = '80'


def landing_declines(days=14):
    """Landing declines per queue over the window: jobs whose payload
    exited with the decline code, counted by computingsite with the
    latest end time. Keyed by queue name; UTC-aware datetimes."""
    conn = connections['panda']
    since = timezone.now() - timedelta(days=days)
    sql = f"""
        SELECT "computingsite", COUNT(*), MAX("endtime")
        FROM (
            SELECT "pandaid", "computingsite", "endtime"
            FROM "{PANDA_SCHEMA}"."jobsactive4"
            WHERE "transexitcode" = %s AND "modificationtime" >= %s
            UNION
            SELECT "pandaid", "computingsite", "endtime"
            FROM "{PANDA_SCHEMA}"."jobsarchived4"
            WHERE "transexitcode" = %s AND "modificationtime" >= %s
        ) declined
        GROUP BY "computingsite"
    """
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, [LANDING_DECLINE_EXIT, since,
                                 LANDING_DECLINE_EXIT, since])
            rows = cursor.fetchall()
    except Exception as e:                                   # noqa: BLE001
        logger.error(f"landing_declines failed: {e}")
        return {'error': str(e)}
    return {
        row[0]: {
            'count': row[1],
            'last': (row[2].replace(tzinfo=dt_timezone.utc).isoformat()
                     if row[2] is not None else None),
        }
        for row in rows
    }


def node_declines(days=14):
    """Landing declines per worker node, against what that node did produce.

    A decline is the payload refusing a bad landing in its first seconds
    (exit ``LANDING_DECLINE_EXIT``), so a node that declines is telling the
    system what it cannot do. What survives in the job record is the exit
    code, the queue and the node; what names the endpoint that refused and
    why is the payload's own report, filed per job by the sweep
    (swf-epicprod docs/JOB_REPORTING.md). This joins the two.

    Every node is reported with the jobs it finished in the same window, so
    a busy node is not read as a bad one, and with its decline reasons in
    the node's own words. Sorted by declines, most first.
    """
    conn = connections['panda']
    since = timezone.now() - timedelta(days=days)
    host_expr = 'regexp_replace(COALESCE("modificationhost", \'\'), \'^.*@\', \'\')'
    sql = f"""
        SELECT {host_expr} AS node, "computingsite",
               COUNT(*) FILTER (WHERE "transexitcode" = %s) AS declines,
               COUNT(*) FILTER (WHERE "jobstatus" = 'finished') AS finished,
               COUNT(*) AS jobs,
               MAX("endtime") FILTER (WHERE "transexitcode" = %s) AS last_decline
        FROM (
            SELECT "pandaid", "computingsite", "modificationhost", "endtime",
                   "transexitcode", "jobstatus"
            FROM "{PANDA_SCHEMA}"."jobsactive4"
            WHERE "modificationtime" >= %s
            UNION
            SELECT "pandaid", "computingsite", "modificationhost", "endtime",
                   "transexitcode", "jobstatus"
            FROM "{PANDA_SCHEMA}"."jobsarchived4"
            WHERE "modificationtime" >= %s
        ) j
        GROUP BY node, "computingsite"
        HAVING COUNT(*) FILTER (WHERE "transexitcode" = %s) > 0
        ORDER BY declines DESC
    """
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, [LANDING_DECLINE_EXIT, LANDING_DECLINE_EXIT,
                                 since, since, LANDING_DECLINE_EXIT])
            rows = cursor.fetchall()
    except Exception as e:                                   # noqa: BLE001
        logger.error(f"node_declines failed: {e}")
        return {'error': str(e), 'nodes': [], 'days': days}

    nodes = []
    for node, site, declines, finished, jobs, last in rows:
        nodes.append({
            'node': node or 'unknown',
            'site': site or 'unknown',
            'declines': declines,
            'finished': finished,
            'jobs': jobs,
            'decline_rate': round(declines / jobs, 3) if jobs else None,
            'last_decline': (last.replace(tzinfo=dt_timezone.utc).isoformat()
                             if last is not None else None),
            'reasons': [],
        })
    _attach_decline_reasons(nodes, since)
    return {'nodes': nodes, 'days': days,
            'declines_total': sum(n['declines'] for n in nodes)}


def _attach_decline_reasons(nodes, since):
    """The nodes' own account of why they declined, from the filed reports.

    The report is the only place the refused endpoint and the reason exist;
    the sweep files it with the node it ran on. A node with no filed report
    yet keeps an empty reason list rather than a guess.
    """
    if not nodes:
        return
    by_node = {n['node']: n for n in nodes}
    try:
        from monitor_app.models import EpicProdJob
        rows = (EpicProdJob.objects
                .filter(updated_at__gte=since)
                .only('pandaid', 'data')[:5000])
        for job in rows:
            filed = (job.data or {}).get('payload_report') or {}
            report = filed.get('report')
            if not isinstance(report, dict):
                continue
            if report.get('exit_code') != LANDING_DECLINE_EXIT:
                continue
            node = (filed.get('node') or '').split('@')[-1]
            entry = by_node.get(node)
            if entry is None:
                continue
            reason = (report.get('note')
                      or (report.get('landing') or {}).get('reason')
                      or '')
            endpoint = (report.get('landing') or {}).get('endpoint') or ''
            said = ' — '.join(part for part in (endpoint, reason) if part)
            if said and said not in entry['reasons']:
                entry['reasons'].append(said)
    except Exception as e:                                   # noqa: BLE001
        logger.error(f"decline reasons unavailable: {e}")


def get_queue(panda_queue):
    """Get full configuration for a single PanDA queue."""
    conn = connections['panda']

    sql = f"""
        SELECT "panda_queue", "data", "last_update"
        FROM "{PANDA_SCHEMA}"."schedconfig_json"
        WHERE "panda_queue" = %s
    """

    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, [panda_queue])
            row = cursor.fetchone()
    except Exception as e:
        logger.error(f"get_queue failed: {e}")
        return {"error": str(e)}

    if not row:
        return {"error": f"Queue '{panda_queue}' not found"}

    data = row[1] or {}
    # Strip None values for readability
    config = {k: v for k, v in data.items() if v is not None}
    config['panda_queue'] = row[0]
    config['last_update'] = row[2].isoformat() if row[2] else None

    return {"queue": config}


def job_outcomes(days=7, site=None, start_time=None, end_time=None,
                 include_closed=False, execsite=None, taskid=None,
                 registration=None, username=None):
    """Completed-job outcomes over time for the jobs page's graphical
    view: finished/failed/cancelled counts per Eastern-time bucket, and
    closed when asked for (never-run jobs; see get_activity), each with
    its cumulative integral over the window. Bins
    are hourly up to three days, daily beyond. Rows are deduplicated
    across the active and archived tables by (pandaid, endtime,
    status)."""
    from zoneinfo import ZoneInfo

    if start_time is not None or end_time is not None:
        if (start_time is None or end_time is None
                or start_time >= end_time):
            return {'error': 'start_time and end_time must form a range'}
        window_start = start_time
        window_end = end_time
        days = (window_end - window_start).total_seconds() / 86400
    else:
        try:
            days = float(days)
        except (TypeError, ValueError):
            return {'error': 'days must be a number'}
        window_end = timezone.now()
        window_start = window_end - timedelta(days=days)
    bucket = 'hour' if days <= 3 else 'day'

    filters = ''
    extra_params = []
    if site:
        clause, vals = site_clause(site)
        filters += f' AND {clause}'
        extra_params.extend(vals)
    if execsite:
        filters += ' AND "destinationsite" = %s'
        extra_params.append(execsite)
    if taskid:
        filters += ' AND "jeditaskid" = %s'
        extra_params.append(int(taskid))
    if username:
        clause, values = _effective_username_filter('produsername', username)
        filters += ' AND ' + clause
        extra_params.extend(values)
    clause, values = _registration_clause(registration)
    if clause:
        filters += ' AND ' + clause
        extra_params.extend(values)
    statuses = ('finished', 'failed', 'cancelled') + (
        ('closed',) if include_closed else ())
    where = (
        '"endtime" > %s AND "endtime" <= %s'
        ' AND "jobstatus" IN (' + ', '.join(f"'{s}'" for s in statuses) + ')'
        + filters)
    params = [window_start, window_end] + extra_params
    sql = f'''
        SELECT date_trunc(%s, "endtime" AT TIME ZONE 'UTC'
                              AT TIME ZONE 'America/New_York') AS bin,
               "jobstatus", COUNT(*)
        FROM (
            SELECT "pandaid", "endtime", "jobstatus"
            FROM "{PANDA_SCHEMA}"."jobsactive4" WHERE {where}
            UNION
            SELECT "pandaid", "endtime", "jobstatus"
            FROM "{PANDA_SCHEMA}"."jobsarchived4" WHERE {where}
        ) completed
        GROUP BY 1, 2 ORDER BY 1
    '''
    conn = connections['panda']
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, [bucket] + params + params)
            rows = cursor.fetchall()
    except Exception as e:                                   # noqa: BLE001
        logger.error('job_outcomes query failed: %s', e)
        return {'error': str(e)}

    # Every bin in the window renders — a quiet day is a zero, not a
    # missing bar. Bin stamps are naive Eastern wall time, matching
    # the SQL truncation.
    et = ZoneInfo('America/New_York')
    start_local = window_start.astimezone(et)
    end_local = window_end.astimezone(et)
    if bucket == 'day':
        cursor_local = start_local.replace(
            hour=0, minute=0, second=0, microsecond=0)
        step = timedelta(days=1)
    else:
        cursor_local = start_local.replace(
            minute=0, second=0, microsecond=0)
        step = timedelta(hours=1)
    bins = []
    while cursor_local <= end_local:
        bins.append(cursor_local.replace(tzinfo=None))
        cursor_local = cursor_local + step

    counts = {}
    for bin_time, status, count in rows:
        counts.setdefault(status, {})[bin_time] = int(count)
    series = []
    for status in statuses:
        per_bin = counts.get(status)
        if not per_bin:
            continue
        values = [per_bin.get(b, 0) for b in bins]
        cumulative = []
        total = 0
        for value in values:
            total += value
            cumulative.append(total)
        series.append({'status': status, 'values': values,
                       'cumulative': cumulative, 'total': total})
    return {
        'bucket': bucket,
        'bins': [b.isoformat() for b in bins],
        'series': series,
        'site': site or '',
        'taskid': int(taskid) if taskid else None,
        'execsite': execsite or '',
        'username': username or '',
        'registration': registration or '',
        'window': {'start': window_start.isoformat(),
                   'end': window_end.isoformat(),
                   'days': days, 'timezone': 'America/New_York'},
    }


# The OSG pool is the special case among the queues: one PanDA queue
# submits into the OSG pool and its jobs run at many sites. The pilot
# (pilot user epic, since 2026-08-13) reads GLIDEIN_Site from the
# glidein's machine ad and records it as the job's destinationsite; that
# is the execute site. Older records carry only the worker-node host, and
# for those the host's domain names the site through this table; a
# domain absent here shows as itself, a bare hostname as unresolved, and
# a job whose host is the submit host never reached a worker node.
EXECUTE_SITE_NAMES = {
    'uconn.edu': 'UConn',
    'fsu.edu': 'FSU',
    'illinois.edu': 'Illinois',
    'iu.edu': 'Indiana',
    'infn.it': 'INFN',
    'mwt2.org': 'MWT2',
    'osris.org': 'OSiRIS',
    'unl.edu': 'Nebraska',
    'uwm.edu': 'UW-Milwaukee',
    'wisc.edu': 'Wisconsin',
    'alliancecan.ca': 'Alliance Canada',
    'umanitoba.ca': 'Manitoba',
    'ucsd.edu': 'UCSD',
    'mit.edu': 'MIT',
    'syr.edu': 'Syracuse',
    'gla.ac.uk': 'Glasgow',
    'in2p3.fr': 'IN2P3',
    'jlab.org': 'JLab',
    'bnl.gov': 'BNL-SDCC',
    'nersc.gov': 'NERSC',
}
PRIVATE_DOMAIN_TAILS = {'cluster', 'local', 'localdomain', 'internal', 'lan', 'novalocal'}
SUBMIT_HOST_KEY = 'submit-host'
NOT_DISPATCHED_LABEL = 'not dispatched (submit host)'
UNRESOLVED_LABEL = 'unresolved (bare hostname)'


SITE_KEY_PREFIX = 'site:'


def execute_site_key_sql():
    """Shared execution-site key for rows exposing host and dest_site."""
    return (
        "CASE WHEN COALESCE(dest_site, '') <> '' THEN 'site:' || dest_site "
        "WHEN host ~ '^(osgsub|pandaharvester)' THEN 'submit-host' "
        "WHEN host ~* '^fc[0-9]{4,6}([.]|$)' THEN 'site:ComputeCanada-Fir' "
        "WHEN host LIKE '%%.cnaf.infn.it' THEN 'site:CNAF' "
        "WHEN host ~* '^CRUSH-OSG' THEN 'site:SU-ITS' "
        r"ELSE COALESCE(substring(host from '([^.]+\.[^.]+)$'), '') END"
    )


def execute_site_label(key):
    """Site label for the execute-site key the breakdown query derives:
    'site:<name>' for the pilot-reported glidein site (used verbatim),
    a worker-node domain, '' for a bare hostname, or the submit-host
    marker for a job that never reached a worker node."""
    key = str(key or '')
    if key.startswith(SITE_KEY_PREFIX):
        return key[len(SITE_KEY_PREFIX):]
    if key == SUBMIT_HOST_KEY:
        return NOT_DISPATCHED_LABEL
    # A private pseudo-domain (node31.cluster, host.local) names a node,
    # not a site; it is as unresolved as a bare hostname.
    if not key or key.rsplit('.', 1)[-1].lower() in PRIVATE_DOMAIN_TAILS:
        return UNRESOLVED_LABEL
    return EXECUTE_SITE_NAMES.get(key.lower(), key)


def osg_pool_queues():
    """The PanDA queues that submit into the OSG pool: those whose CRIC
    catchall carries osgpool=true (schedconfig_json)."""
    sql = f"""
        SELECT "panda_queue" FROM "{PANDA_SCHEMA}"."schedconfig_json"
        WHERE lower(replace("data"->>'catchall', ' ', '')) LIKE '%%osgpool=true%%'
    """
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(sql)
            return sorted(row[0] for row in cursor.fetchall())
    except Exception as e:
        logger.error(f"osg_pool_queues query failed: {e}")
        return []


def queue_types():
    """{panda_queue: CRIC type} for every queue in schedconfig_json."""
    sql = f"""SELECT "panda_queue", "data"->>'type' FROM "{PANDA_SCHEMA}"."schedconfig_json\""""
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(sql)
            return {row[0]: (row[1] or '') for row in cursor.fetchall()}
    except Exception as e:
        logger.error(f"queue_types query failed: {e}")
        return {}


def resource_usage(days=30, site=None, username=None, taskid=None,
                   start_time=None, end_time=None, bucket=None,
                   series_rollup=False, execute_sites=False,
                   processingtype=None):
    """Aggregate resource usage for finished jobs, optionally of one
    processing type (``epicproduction`` for ePIC production alone).

    With ``bucket`` and ``execute_sites``, the result also carries the
    OSG pool's execute-site breakdown: ``execute_series``, the same
    per-bucket metrics per (OSG pool queue, execute site), the execute
    site being the pilot-reported glidein site (``destinationsite``) or,
    where a record predates that report, the worker-node host's site; and
    ``execute_sites``, each OSG pool queue with its execute sites, largest
    first. The OSG pool queues are those whose CRIC catchall carries
    osgpool=true; no other queue gets a breakdown.

    Core-hour metrics:
    - allocated: cores × wall time of every job that ran, finished or
      failed (a failed job holds its allocation like any other);
    - used: cpuconsumptiontime of finished jobs, the CPU that produced
      results; efficiency is used over allocated. An Event Service
      consumer job's PanDA CPU time is the pilot's own process, not its
      slots', so its used core-hours are its allocation times its
      measured saved-processing share, whatever its status (the stored
      measure, compute_efficiency.stored_es_fractions; COMPUTE_EFFICIENCY.md,
      Event Service jobs); a job not yet measured keeps PanDA's figure and
      is counted in es_unmeasured, beside es_jobs;
    - failed_core_hours: the allocation held by failed jobs (wasted),
      less the measured saved processing of failed Event Service jobs.

    job_count counts finished jobs; failed_count counts jobs ending
    'failed' in the window by end time (a failed job that never started
    counts here and holds no allocation). Pre-running queue time is
    excluded throughout.
    """
    def _time(value, label):
        if value in (None, ''):
            return None
        parsed = value if isinstance(value, datetime) else parse_datetime(str(value))
        if parsed is None:
            raise ValueError(f'{label} must be an ISO-8601 timestamp')
        if timezone.is_naive(parsed):
            parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
        return parsed

    explicit_start = start_time not in (None, '')
    try:
        window_end = _time(end_time, 'end_time') or timezone.now()
        window_start = _time(start_time, 'start_time')
        if window_start is None:
            window_start = window_end - timedelta(days=float(days))
        if window_start >= window_end:
            raise ValueError('start_time must be before end_time')
    except (TypeError, ValueError) as exc:
        return {'error': str(exc)}

    bucket = str(bucket or '').strip().lower()
    if bucket not in {'', 'day', 'week'}:
        return {'error': "bucket must be 'day' or 'week'"}
    if series_rollup and not bucket:
        return {'error': 'series_rollup requires a day or week bucket'}
    conn = connections['panda']

    filters = ''
    extra_params = []

    if site:
        clause, val = like_or_eq('computingsite', site)
        filters += f' AND {clause}'
        extra_params.append(val)
    if username:
        clause, val = like_or_eq('produsername', username)
        filters += f' AND {clause}'
        extra_params.append(val)
    if taskid:
        filters += ' AND "jeditaskid" = %s'
        extra_params.append(taskid)
    if processingtype:
        clause, val = like_or_eq('processingtype', processingtype)
        filters += f' AND {clause}'
        extra_params.append(val)

    base_where = (
        '"endtime" >= %s'
        ' AND "endtime" < %s'
        ' AND (("jobstatus" = \'finished\''
        '       AND "starttime" IS NOT NULL'
        '       AND "endtime" IS NOT NULL)'
        '      OR "jobstatus" = \'failed\')'
        + filters
    )
    base_params = [window_start, window_end] + extra_params

    inner_fields = (
        '"computingsite", "produsername", "jobstatus", '
        '"cpuconsumptiontime", "actualcorecount", "corecount", '
        '"starttime", "endtime", "pandaid", "eventservice"'
    )

    # Allocation is held by every job that ran, finished or failed; used CPU
    # is what finished jobs consumed; the allocation held by failed jobs is
    # reported on its own as failed_core_hours (wasted). Event Service
    # consumer jobs leave the database as (pandaid, allocated hours, PanDA
    # CPU hours, finished) for the measured correction in _raw_metrics.
    from ..compute_efficiency import ES_CONSUMERS, stored_es_fractions
    ran = '"starttime" IS NOT NULL AND "endtime" IS NOT NULL'
    es = f'COALESCE("eventservice", 0) IN ({",".join(map(str, ES_CONSUMERS))})'
    alloc = ('EXTRACT(EPOCH FROM ("endtime" - "starttime"))'
             ' * COALESCE("actualcorecount", "corecount", 1)')
    agg_cols = f"""
        COUNT(*) FILTER (WHERE "jobstatus" = 'finished') as job_count,
        COALESCE(SUM({alloc}) FILTER (WHERE {ran}), 0) / 3600.0 as allocated_core_hours,
        COALESCE(SUM("cpuconsumptiontime")
                 FILTER (WHERE "jobstatus" = 'finished' AND NOT {es}), 0) / 3600.0 as used_core_hours,
        COALESCE(SUM(
            EXTRACT(EPOCH FROM ("endtime" - "starttime"))
        ) FILTER (WHERE {ran}), 0) / 3600.0 as wall_hours,
        COUNT(*) FILTER (WHERE "jobstatus" = 'failed') as failed_count,
        COALESCE(SUM({alloc}) FILTER (WHERE "jobstatus" = 'failed' AND {ran}), 0) / 3600.0
            as failed_core_hours,
        ARRAY_AGG(ARRAY[
            "pandaid"::float8, ({alloc})::float8 / 3600.0,
            COALESCE("cpuconsumptiontime", 0)::float8 / 3600.0,
            CASE WHEN "jobstatus" = 'finished' THEN 1.0 ELSE 0.0 END
        ]) FILTER (WHERE {es} AND {ran}) as es_jobs
    """
    es_measured = {}

    def _run(group_col=None):
        select = f'"{group_col}", {agg_cols}' if group_col else agg_cols
        group = f'GROUP BY "{group_col}" ORDER BY allocated_core_hours DESC' if group_col else ''
        sql = f"""
            SELECT {select} FROM (
                SELECT {inner_fields}
                FROM "{PANDA_SCHEMA}"."jobsactive4" WHERE {base_where}
                UNION ALL
                SELECT {inner_fields}
                FROM "{PANDA_SCHEMA}"."jobsarchived4" WHERE {base_where}
            ) combined
            {group}
        """
        with conn.cursor() as cursor:
            cursor.execute(sql, base_params + base_params)
            return cursor.fetchall()

    def _raw_metrics(row, offset=0):
        values = {
            'job_count': int(row[offset] or 0),
            'allocated_core_hours': float(row[offset + 1]),
            'used_core_hours': float(row[offset + 2]),
            'wall_hours': float(row[offset + 3]),
            'failed_count': int(row[offset + 4] or 0),
            'failed_core_hours': float(row[offset + 5]),
            'es_jobs': 0,
            'es_unmeasured': 0,
        }
        for pandaid, hours, cpu_hours, finished in row[offset + 6] or []:
            values['es_jobs'] += 1
            share = es_measured.get(int(pandaid))
            if share is None:
                values['es_unmeasured'] += 1
                if finished:
                    values['used_core_hours'] += cpu_hours
                continue
            values['used_core_hours'] += hours * share
            if not finished:
                values['failed_core_hours'] -= hours * share
        return values

    def _rounded_metrics(values, precision=1):
        return {
            'job_count': values['job_count'],
            'allocated_core_hours': round(values['allocated_core_hours'], precision),
            'used_core_hours': round(values['used_core_hours'], precision),
            'wall_hours': round(values['wall_hours'], precision),
            'failed_count': values['failed_count'],
            'failed_core_hours': round(values['failed_core_hours'], precision),
            'es_jobs': values['es_jobs'],
            'es_unmeasured': values['es_unmeasured'],
        }

    try:
        es_measured.update(stored_es_fractions())
        series = []
        series_raw = []
        execute_series = []
        execute_site_map = {}
        if bucket:
            bucket_timezone = timezone.get_current_timezone_name()
            sql = f"""
                SELECT date_trunc(
                           '{bucket}',
                           ("endtime" AT TIME ZONE 'UTC') AT TIME ZONE %s
                       ) AS bucket_start,
                       "computingsite", {agg_cols}
                FROM (
                    SELECT {inner_fields}
                    FROM "{PANDA_SCHEMA}"."jobsactive4" WHERE {base_where}
                    UNION ALL
                    SELECT {inner_fields}
                    FROM "{PANDA_SCHEMA}"."jobsarchived4" WHERE {base_where}
                ) combined
                GROUP BY bucket_start, "computingsite"
                ORDER BY bucket_start, "computingsite"
            """
            with conn.cursor() as cursor:
                cursor.execute(sql, [bucket_timezone] + base_params + base_params)
                time_rows = cursor.fetchall()
            for row in time_rows:
                raw = _raw_metrics(row, offset=2)
                entry = _rounded_metrics(raw, precision=4)
                entry['bucket_start'] = row[0].isoformat()
                entry['site'] = row[1] or 'unknown'
                series.append(entry)
                series_raw.append((entry['site'], raw))

        pool_queues = osg_pool_queues() if (bucket and execute_sites) else []
        if pool_queues:
            # Key: the pilot-reported glidein site when present; else the
            # submit-host marker for a job that never left the harvester
            # host; else the last two labels of the execute host
            # ("<slot>@<host>" or "<host>"); else '' for a bare hostname.
            host_expr = 'regexp_replace(COALESCE("modificationhost", \'\'), \'^.*@\', \'\')'
            key_expr = execute_site_key_sql()
            pool_where = base_where + ' AND "computingsite" = ANY(%s)'
            pool_params = base_params + [pool_queues]
            sql = f"""
                SELECT date_trunc(
                           '{bucket}',
                           ("endtime" AT TIME ZONE 'UTC') AT TIME ZONE %s
                       ) AS bucket_start,
                       "computingsite", {key_expr} AS execute_key, {agg_cols}
                FROM (
                    SELECT {inner_fields}, {host_expr} AS host, "destinationsite" AS dest_site
                    FROM "{PANDA_SCHEMA}"."jobsactive4" WHERE {pool_where}
                    UNION ALL
                    SELECT {inner_fields}, {host_expr} AS host, "destinationsite" AS dest_site
                    FROM "{PANDA_SCHEMA}"."jobsarchived4" WHERE {pool_where}
                ) combined
                GROUP BY bucket_start, "computingsite", execute_key
                ORDER BY bucket_start, "computingsite", execute_key
            """
            with conn.cursor() as cursor:
                cursor.execute(sql, [bucket_timezone] + pool_params + pool_params)
                exec_rows = cursor.fetchall()
            metric_names = (
                'job_count', 'allocated_core_hours',
                'used_core_hours', 'wall_hours', 'failed_count',
                'failed_core_hours', 'es_jobs', 'es_unmeasured',
            )
            merged = {}            # (bucket, queue, label) -> raw metrics
            per_queue = {}         # queue -> {label: weight}
            for row in exec_rows:
                queue = row[1] or 'unknown'
                label = execute_site_label(row[2])
                raw = _raw_metrics(row, offset=3)
                key = (row[0].isoformat(), queue, label)
                target = merged.setdefault(key, {name: 0 for name in metric_names})
                for name in metric_names:
                    target[name] += raw[name]
                per_queue.setdefault(queue, {}).setdefault(label, 0)
                per_queue[queue][label] += raw['allocated_core_hours'] + raw['failed_count']
            for (bucket_start, queue, label), values in merged.items():
                entry = _rounded_metrics(values, precision=4)
                entry['bucket_start'] = bucket_start
                entry['site'] = queue
                entry['execute_site'] = label
                execute_series.append(entry)
            execute_site_map = {
                q: [label for label, _ in sorted(labels.items(), key=lambda x: -x[1])]
                for q, labels in per_queue.items()}

        if series_rollup:
            metric_names = (
                'job_count', 'allocated_core_hours',
                'used_core_hours', 'wall_hours', 'failed_count',
                'failed_core_hours', 'es_jobs', 'es_unmeasured',
            )
            totals_raw = {name: 0 for name in metric_names}
            sites_raw = {}
            for site_name, values in series_raw:
                site_values = sites_raw.setdefault(
                    site_name, {name: 0 for name in metric_names})
                for name in metric_names:
                    totals_raw[name] += values[name]
                    site_values[name] += values[name]
            totals = _rounded_metrics(totals_raw)
            by_site = []
            for site_name, values in sites_raw.items():
                entry = _rounded_metrics(values)
                entry['site'] = site_name
                by_site.append(entry)
            by_site.sort(
                key=lambda entry: entry['allocated_core_hours'], reverse=True)
            by_user = []
        else:
            rows = _run()
            totals = _rounded_metrics(_raw_metrics(rows[0])) if rows else {
                'job_count': 0, 'allocated_core_hours': 0,
                'used_core_hours': 0, 'wall_hours': 0, 'failed_count': 0,
                'failed_core_hours': 0, 'es_jobs': 0, 'es_unmeasured': 0,
            }

            by_site = []
            for row in _run('computingsite'):
                entry = _rounded_metrics(_raw_metrics(row, offset=1))
                entry['site'] = row[0] or 'unknown'
                by_site.append(entry)

            by_user = []
            for row in _run('produsername'):
                entry = _rounded_metrics(_raw_metrics(row, offset=1))
                entry['user'] = row[0]
                by_user.append(entry)

    except Exception as e:
        logger.error(f"resource_usage query failed: {e}")
        return {"error": str(e)}

    return {
        "totals": totals,
        "by_site": by_site,
        "by_user": by_user,
        "series": series,
        "execute_series": execute_series,
        "execute_sites": execute_site_map,
        "window": {
            "start_time": window_start.isoformat(),
            "end_time": window_end.isoformat(),
            "bucket": bucket or None,
            "bucket_timezone": (timezone.get_current_timezone_name()
                                if bucket else None),
            "time_field": "endtime",
        },
        "filters": {
            "days": None if explicit_start else days,
            "site": site,
            "username": username,
            "taskid": taskid,
            "processingtype": processingtype,
            "start_time": window_start.isoformat(),
            "end_time": window_end.isoformat(),
            "bucket": bucket or None,
        },
    }


# The order the epicprod payload runs its stages in (swf-epicprod
# docs/EPICPROD_PAYLOAD.md). The report carries them as an object, and a
# filed copy has lost the writing order to jsonb, so presentation restores it.
PAYLOAD_STAGE_ORDER = [
    'input', 'simulation', 'events', 'reconstruction', 'metadata',
    'logs', 'validation', 'registration',
]


# A pilot that runs several jobs in turn writes them all to one stdout:
# each job's part opens with "processing PanDA job <id>" and the pilot
# writes "Ready for new job" between one job and the next.
_PILOT_JOB_RE = re.compile(r'\| processing PanDA job (\d+)\b')
_PILOT_NEXT_JOB = 'Ready for new job'


def pilot_log_section(text, pandaid):
    """The part of a pilot's stdout that belongs to job ``pandaid``: the
    whole text when the log names no job, the job's own part when it names
    this one, and '' when it names only other jobs."""
    lines = (text or '').splitlines(keepends=True)
    named = [(i, int(m.group(1))) for i, line in enumerate(lines)
             for m in [_PILOT_JOB_RE.search(line)] if m]
    if not named:
        return text
    own = [i for i, p in named if p == int(pandaid)]
    if not own:
        return ''
    at = own[0]
    begin = next((k + 1 for k in range(at - 1, -1, -1) if _PILOT_NEXT_JOB in lines[k]), 0)
    end = next((k for k in range(at + 1, len(lines)) if _PILOT_NEXT_JOB in lines[k]), len(lines))
    return ''.join(lines[begin:end])


def _payload_report(conn, pandaid):
    """The epicprod payload's own report of this job, from the PanDA
    metatable, shaped for display.

    The payload writes ``payload-report.json`` on every exit path; the
    dispatcher carries it in ``jobReport.json`` under ``payload``, and the
    pilot ships that whole object as job metadata (the server keeps
    metadata for finished jobs, so a failed job has none). What the
    payload reports is what the job did stage by stage, which the job
    record cannot express: see swf-epicprod docs/EPICPROD_PAYLOAD.md.

    Returns a dict with the events, the stages in run order paired with
    their prmon measurements, the outputs and the registration outcome,
    or None when the job carries no payload report. Never raises: an
    unreadable or unexpected metadata blob leaves the page without the
    card rather than failing it.
    """
    report, source = None, ''
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                f'SELECT "metadata" FROM "{PANDA_SCHEMA}"."metatable" WHERE "pandaid" = %s',
                [pandaid])
            row = cursor.fetchone()
    except Exception as e:
        logger.error(f"payload report query failed for job {pandaid}: {e}")
        row = None

    if row and row[0]:
        raw = row[0]
        try:
            metadata = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError) as e:
            logger.error(
                f"payload report metadata unparsable for job {pandaid}: {e}")
            metadata = None
        if isinstance(metadata, dict) and isinstance(metadata.get('payload'), dict):
            report, source = metadata['payload'], 'metatable'

    if report is None:
        # The metatable holds metadata for finished jobs only, so a failed
        # job's account is the one the sweep filed from the object store
        # (swf-epicprod docs/JOB_REPORTING.md). That is the whole point of
        # the channel: the jobs with no metadata are the ones worth reading.
        report, source = _filed_payload_report(pandaid), 'swept'
    if not isinstance(report, dict):
        return None

    stages = report.get('stages') or {}
    prmon = report.get('prmon') or {}
    rows = []
    # Run order, not key order: a report filed by the sweep has been through
    # a jsonb column, which does not preserve the order the payload wrote its
    # keys in. The payload's own sequence names the order; a stage it does not
    # name falls to the end, in the order its timestamps give.
    def _run_order(item):
        name, stage = item
        stage = stage if isinstance(stage, dict) else {}
        known = (PAYLOAD_STAGE_ORDER.index(name)
                 if name in PAYLOAD_STAGE_ORDER else len(PAYLOAD_STAGE_ORDER))
        return (known, str(stage.get('started_at') or stage.get('ended_at') or ''),
                name)

    for name, stage in sorted(stages.items(), key=_run_order):
        if not isinstance(stage, dict):
            continue
        measured = prmon.get(name)
        # The output stages are measured per output, so a stage carries
        # whichever measurement names it.
        if not isinstance(measured, dict):
            measured = next(
                (v for k, v in prmon.items()
                 if isinstance(v, dict) and k.startswith(f'{name}_')), {})
        trend = measured.get('trend') or {}
        rows.append({
            'name': name,
            'status': stage.get('status'),
            'wall_s': stage.get('wall_s'),
            'detail': ', '.join(stage.get('detail') or []),
            'cpu_s': (measured.get('cpu_user_s') or 0) + (measured.get('cpu_sys_s') or 0)
                     if measured else None,
            'cpu_efficiency': measured.get('cpu_efficiency'),
            'rss_max_kb': measured.get('rss_max_kb'),
            'read_bytes': measured.get('rchar_bytes'),
            'write_bytes': measured.get('wchar_bytes'),
            'memory_growth_kb_per_s': trend.get('memory_growth_kb_per_s'),
            'samples': trend.get('samples'),
        })

    return {
        'payload_version': report.get('payload_version') or '',
        'exit_code': report.get('exit_code'),
        'events': report.get('events') or {},
        'stages': rows,
        'outputs': [dict(v, kind=k) for k, v in (report.get('outputs') or {}).items()
                    if isinstance(v, dict)],
        'registration': report.get('registration') or {},
        'note': report.get('note') or '',
        'source': source,
    }


def _filed_payload_report(pandaid):
    """The report the sweep filed beside the job record, or None.

    Never raises: this is one card on a page.
    """
    try:
        from monitor_app.models import EpicProdJob
        job = EpicProdJob.objects.filter(pandaid=pandaid).only('data').first()
    except Exception as e:                                    # noqa: BLE001
        logger.error(f"filed payload report unreadable for job {pandaid}: {e}")
        return None
    if job is None:
        return None
    filed = (job.data or {}).get('payload_report') or {}
    report = filed.get('report')
    return report if isinstance(report, dict) else None


def _quantile(values, fraction):
    """The value at a fraction of the way through sorted values."""
    if not values:
        return None
    ordered = sorted(values)
    index = min(int(fraction * (len(ordered) - 1) + 0.5), len(ordered) - 1)
    return ordered[index]


def task_payload_rollup(jeditaskid, limit=2000):
    """What the payload reported across a task's jobs, as a distribution.

    One job's report says what that job did; a task's worth of them says
    what the work costs and how much it varies, which is what sizing, the
    scout gate and the site comparison need. Per stage: how many jobs
    reached it, the middle and the slow tail of its wall time and CPU, the
    middle of its CPU efficiency and peak memory. Reports come from the
    PanDA metatable, so only finished jobs contribute; the count that did
    is reported with the numbers rather than implied.

    Returns None when no job of the task carries a payload report. Never
    raises: this is one card on a page.
    """
    conn = connections['panda']
    try:
        with conn.cursor() as cursor:
            # The metatable is keyed by job alone, so the task's jobs come
            # from the archive, which is also where a job with metadata
            # always is: the server keeps metadata for finished jobs.
            cursor.execute(
                f'SELECT m."pandaid", m."metadata" FROM "{PANDA_SCHEMA}"."metatable" m '
                f'JOIN "{PANDA_SCHEMA}"."jobsarchived4" j ON j."pandaid" = m."pandaid" '
                f'WHERE j."jeditaskid" = %s LIMIT %s', [jeditaskid, limit])
            rows = cursor.fetchall()
    except Exception as e:
        logger.error(f"payload rollup query failed for task {jeditaskid}: {e}")
        rows = []

    # Two sources, because the server keeps metadata for finished jobs only:
    # the metatable for those, and the reports the sweep filed for the failed
    # ones. Without the second, a task's distribution is the distribution of
    # its successes, which is the wrong half to size a campaign on.
    reports = []
    have = set()
    for pandaid, raw in rows:
        if not raw:
            continue
        try:
            metadata = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError):
            continue
        report = metadata.get('payload') if isinstance(metadata, dict) else None
        if isinstance(report, dict):
            have.add(int(pandaid))
            reports.append((report, 'metatable'))
    swept_jobs = 0
    try:
        # By the task's job ids rather than by EpicProdJob.jeditaskid: a row
        # the sweep created for a job the inventory never synced knows its
        # own pandaid and nothing else, and PanDA is the authority on which
        # jobs belong to the task.
        with conn.cursor() as cursor:
            cursor.execute(
                f'SELECT "pandaid" FROM "{PANDA_SCHEMA}"."jobsarchived4" '
                f'WHERE "jeditaskid" = %s '
                f'UNION SELECT "pandaid" FROM "{PANDA_SCHEMA}"."jobsactive4" '
                f'WHERE "jeditaskid" = %s LIMIT %s',
                [jeditaskid, jeditaskid, limit])
            task_pandaids = [int(r[0]) for r in cursor.fetchall()]
    except Exception as e:                                    # noqa: BLE001
        logger.error(f"task job ids unavailable for task {jeditaskid}: {e}")
        task_pandaids = []
    try:
        from monitor_app.models import EpicProdJob
        for job in (EpicProdJob.objects.filter(pandaid__in=task_pandaids)
                    .only('pandaid', 'data')[:limit]):
            if int(job.pandaid) in have:
                continue
            filed = ((job.data or {}).get('payload_report') or {}).get('report')
            if isinstance(filed, dict):
                swept_jobs += 1
                reports.append((filed, 'swept'))
    except Exception as e:                                    # noqa: BLE001
        logger.error(f"swept reports unavailable for task {jeditaskid}: {e}")
    if not reports:
        return None

    stages, events, versions, registrations = {}, [], {}, {}
    contributing = 0
    for report, _source in reports:
        contributing += 1
        version = report.get('payload_version') or 'unknown'
        versions[version] = versions.get(version, 0) + 1
        outcome = (report.get('registration') or {}).get('outcome') or 'none'
        registrations[outcome] = registrations.get(outcome, 0) + 1
        produced = (report.get('events') or {}).get('reconstructed')
        if isinstance(produced, int):
            events.append(produced)
        prmon = report.get('prmon') or {}
        for name, stage in (report.get('stages') or {}).items():
            if not isinstance(stage, dict):
                continue
            bucket = stages.setdefault(
                name, {'jobs': 0, 'failed': 0, 'wall': [], 'cpu': [],
                       'efficiency': [], 'memory': []})
            bucket['jobs'] += 1
            if stage.get('status') == 'fail':
                bucket['failed'] += 1
            if isinstance(stage.get('wall_s'), (int, float)):
                bucket['wall'].append(stage['wall_s'])
            measured = prmon.get(name)
            if not isinstance(measured, dict):
                measured = next(
                    (v for k, v in prmon.items()
                     if isinstance(v, dict) and k.startswith(f'{name}_')), {})
            if measured:
                cpu = (measured.get('cpu_user_s') or 0) + (measured.get('cpu_sys_s') or 0)
                if cpu:
                    bucket['cpu'].append(cpu)
                if measured.get('cpu_efficiency') is not None:
                    bucket['efficiency'].append(measured['cpu_efficiency'])
                if measured.get('rss_max_kb'):
                    bucket['memory'].append(measured['rss_max_kb'])

    if not contributing:
        return None

    rows_out = []
    for name, bucket in stages.items():
        rows_out.append({
            'name': name,
            'jobs': bucket['jobs'],
            'failed': bucket['failed'],
            'wall_median': _quantile(bucket['wall'], 0.5),
            'wall_p90': _quantile(bucket['wall'], 0.9),
            'cpu_median': _quantile(bucket['cpu'], 0.5),
            'efficiency_median': _quantile(bucket['efficiency'], 0.5),
            'memory_median_kb': _quantile(bucket['memory'], 0.5),
        })
    return {
        'jobs': contributing,
        'swept_jobs': swept_jobs,
        'events_total': sum(events),
        'events_median': _quantile(events, 0.5),
        'stages': rows_out,
        'versions': sorted(versions.items(), key=lambda kv: -kv[1]),
        'registrations': sorted(registrations.items(), key=lambda kv: -kv[1]),
        'limited': len(reports) >= limit,
    }


# Every failure reason that reaches PanDA from the batch layer arrives
# as a fixed-width column value, so any reason longer than its column is
# stored cut off with no marker that anything was removed. Measured on
# job 2721305: superrordiag 250 characters, harvester diagmessage 256,
# taskbuffererrordiag 300, each ending mid-word, and nothing in this
# codebase does the cutting. The cut falls at a character count, not at
# a clause, so what survives is the front of the message — which is
# where batch systems put warnings and preamble — and what is removed is
# the end, which is where they put the error. That job's stored text
# ended "sbatch: error: Batch job submission failed:" after two surviving
# sbatch WARNING and INFO lines about the default account and the
# selected partitions, and was read as a queue misconfiguration; the
# removed clause was "I/O error writing script/environment to file", a
# site submit host that could not write to disk. The condor event log
# the harvester keeps holds every reason whole and is served without
# credentials from inside SCDF, so it is the authority whenever a
# batch-layer reason is being assessed.
BATCH_LOG_TIMEOUT_S = 8
BATCH_LOG_MAX_BYTES = 512 * 1024

# Condor's own trailer inside an event's detail. This is the only line
# that is certainly not part of a reason; everything else indented under
# an event is kept, because a filter built on a guess about the format
# drops real text and says nothing about having done so.
_CONDOR_TRAILER_RE = re.compile(r'^Code \d+ Subcode \d+$')
# Event descriptions worth a plain word in the output. A code that is not
# here is still reported, labelled by its number: the log is the
# authority and nothing it says is dropped for not being recognised.
# Names for the codes the corpus actually contains. The unnamed six
# were found by the learning pass over captured logs rather than
# guessed, which is the point of keeping every event: a code with no
# name was already in the record and only read as a number.
CONDOR_EVENT_NAMES = {
    '000': 'submitted', '001': 'executing', '004': 'evicted',
    '005': 'terminated', '006': 'image size updated',
    '007': 'shadow exception', '009': 'aborted', '012': 'held',
    '021': 'remote error', '022': 'disconnected',
    '024': 'grid submit failed', '027': 'submitted to grid resource',
    '029': 'remote status unknown', '040': 'transferring input files',
}


def parse_condor_log(body, source=''):
    """The events a condor event log carries, from its text.

    Pure: no network, no store. Presentation parses the captured copy
    through this, so improving the parser improves every job already
    captured with no refetch and no reprocessing.
    """
    # Format: an event header line "NNN (cluster.proc.sub) DATE TIME
    # description", then indented detail lines, closed by a line of "...".
    events = []
    lines = body.splitlines()
    for i, line in enumerate(lines):
        code = line[:3]
        if not (code.isdigit() and line[3:4] == ' ' and '(' in line):
            continue
        parts = line.split()
        at = ' '.join(parts[2:4]) if len(parts) >= 4 else None
        detail = []
        for follow in lines[i + 1:]:
            if follow.startswith('...'):
                break
            text = follow.strip()
            if text and not _CONDOR_TRAILER_RE.match(text):
                detail.append(text)
        if detail:
            events.append({
                'code': code,
                'event': CONDOR_EVENT_NAMES.get(code, f'event {code}'),
                'at': at,
                'header': line.strip(),
                'text': ' '.join(detail),
            })
    if not events:
        return {'source': source,
                'error': 'no event with detail in the condor log'}
    return {'source': source, 'events': events}


def condor_log_events(batchlog_url, timeout_s=BATCH_LOG_TIMEOUT_S):
    """The condor event log at a URL, fetched and parsed.

    The fallback for a job whose log was never captured. The captured
    copy is preferred wherever one exists, since the source keeps only
    about eighteen days (monitor_app.batch_records).
    """
    if not batchlog_url:
        return None
    from .. import harvester_logs

    try:
        body = harvester_logs.fetch_text(
            batchlog_url, agent='swf-monitor/study_job',
            timeout_s=timeout_s, max_bytes=BATCH_LOG_MAX_BYTES)
    except Exception as e:                                   # noqa: BLE001
        logger.error('condor log fetch failed for %s: %s', batchlog_url, e)
        return {'source': batchlog_url,
                'error': f'{e.__class__.__name__}: {e}'}
    return parse_condor_log(body, source=batchlog_url)


def study_job(pandaid, include_batch_reason=False, include_log_analysis=True,
              fetch_remote=True, log_wait=payload_logs.ASK_WAIT_S):
    """Deep study of a single PanDA job — full record, files, harvester logs, errors.

    ``include_batch_reason`` fetches the harvester's condor event log for
    a job that never started, so the batch system's hold reason is
    reported whole rather than as PanDA's truncation of it. It makes one
    bounded remote call, so callers in a request path leave it off.

    ``fetch_remote`` governs the one remaining outbound call, the NERSC
    portal listing that names a Perlmutter job's log files. A request path
    passes ``False`` and is served the listing captured earlier off that
    path; the sweeps that run outside a request leave it on, and a final
    job's listing is captured as they go.

    ``log_wait`` is how long the log analysis waits, in seconds, for the
    ops agent to bring the log of a job whose log is not cached
    (``payload_logs.ensure_cached``). With 0 it asks and does not wait.
    """
    conn = connections['panda']

    # 1. Full job record from both tables
    field_list = ', '.join(f'"{f}"' for f in STUDY_FIELDS)
    job_sql = f"""
        SELECT {field_list} FROM "{PANDA_SCHEMA}"."jobsactive4" WHERE "pandaid" = %s
        UNION ALL
        SELECT {field_list} FROM "{PANDA_SCHEMA}"."jobsarchived4" WHERE "pandaid" = %s
    """

    try:
        with conn.cursor() as cursor:
            cursor.execute(job_sql, [pandaid, pandaid])
            row = cursor.fetchone()
    except Exception as e:
        logger.error(f"study_job query failed: {e}")
        return {"error": str(e)}

    if not row:
        return {"error": f"Job {pandaid} not found"}

    full_job = row_to_dict(row, STUDY_FIELDS)
    job = dict(full_job)
    job['errors'] = extract_errors(job)

    # A lost-heartbeat failure records the LAST HEARTBEAT as the end
    # time (the Watcher's convention) and the failure instant only as
    # the modification time; stated together, with the silence between,
    # so the record reads as what happened rather than as a job that
    # died seconds after it started.
    if int(job.get('jobdispatchererrorcode') or 0) == 100:
        from datetime import datetime as _dt

        def _when(value):
            if isinstance(value, str):
                try:
                    return _dt.fromisoformat(value)
                except ValueError:
                    return None
            return value if isinstance(value, _dt) else None

        last = _when(job.get('endtime'))
        failed = _when(job.get('modificationtime'))
        started = _when(job.get('starttime'))
        timeline = {'last_heartbeat': job.get('endtime'),
                    'failed_at': job.get('modificationtime')}
        if last and failed and failed > last:
            timeline['silent_minutes'] = round(
                (failed - last).total_seconds() / 60)
        if started and last:
            timeline['heard_for_minutes'] = round(
                (last - started).total_seconds() / 60)
        job['heartbeat_timeline'] = timeline

    # Strip null fields for readability
    job = {k: v for k, v in job.items() if v is not None}

    # Parse pilotid for log URLs
    log_urls = {}
    pilotid = job.get('pilotid', '')
    if pilotid and '|' in pilotid:
        parts = pilotid.split('|')
        stdout_url = parts[0]
        log_urls['pilot_stdout'] = stdout_url
        log_urls['pilot_stderr'] = stdout_url.replace('.out', '.err')
        log_urls['batch_log'] = stdout_url.replace('.out', '.log')
        if len(parts) >= 4:
            job['pilot_type'] = parts[1]
            job['pilot_version'] = parts[3]

    # NERSC Perlmutter pilotid ends in literal 'None' so the synthesized URLs
    # 404. The NERSC portal exposes per-job log dirs instead.
    site = job.get('computingsite') or ''
    log_urls_note = ''
    if site.startswith('NERSC_Perlmutter'):
        # The synthesized pilotid-derived entries 404 on Perlmutter whether or
        # not the listing is to hand, so they go either way.
        log_urls.pop('pilot_stdout', None)
        log_urls.pop('pilot_stderr', None)
        log_urls.pop('batch_log', None)
        portal_urls = _nersc_portal_log_urls(
            site, pandaid, fetch=fetch_remote,
            capture=str(job.get('jobstatus') or '') in _NERSC_PORTAL_FINAL_STATES)
        if portal_urls:
            log_urls.update(portal_urls)
        elif not fetch_remote:
            log_urls_note = (
                'Perlmutter log listing not captured yet — the file names live '
                'only in the NERSC portal listing, which is read off the '
                'request path. Refresh this job to fetch it now.')
        else:
            log_urls_note = ('The NERSC portal did not answer, so its per-job '
                             'log file names are not known for this job.')

    # 2. Files from filestable4
    file_field_list = ', '.join(f'"{f}"' for f in FILE_FIELDS)
    files_sql = f"""
        SELECT {file_field_list}
        FROM "{PANDA_SCHEMA}"."filestable4"
        WHERE "pandaid" = %s
        ORDER BY "type", "lfn"
    """

    files = []
    log_file = None
    try:
        with conn.cursor() as cursor:
            cursor.execute(files_sql, [pandaid])
            for frow in cursor.fetchall():
                fd = row_to_dict(frow, FILE_FIELDS)
                fd = {k: v for k, v in fd.items() if v is not None}
                files.append(fd)
                if fd.get('type') == 'log':
                    log_file = fd
    except Exception as e:
        logger.error(f"study_job files query failed: {e}")
        # Non-fatal — continue with what we have

    # 3. Harvester worker info (condor log URLs)
    harvester = None
    harvester_sql = f"""
        SELECT w."workerid", w."harvesterid", w."stdout", w."stderr", w."batchlog",
               w."errorcode", w."diagmessage", w."status",
               w."starttime", w."endtime"
        FROM "{PANDA_SCHEMA}"."harvester_workers" w
        JOIN "{PANDA_SCHEMA}"."harvester_rel_jobs_workers" r
            ON w."workerid" = r."workerid" AND w."harvesterid" = r."harvesterid"
        WHERE r."pandaid" = %s
    """

    try:
        with conn.cursor() as cursor:
            cursor.execute(harvester_sql, [pandaid])
            hrow = cursor.fetchone()
            if hrow:
                hcols = ['workerid', 'harvesterid', 'stdout', 'stderr', 'batchlog',
                         'errorcode', 'diagmessage', 'status', 'starttime', 'endtime']
                harvester = row_to_dict(hrow, hcols)
                harvester = {k: v for k, v in harvester.items() if v is not None}
                # Use harvester URLs if available (more authoritative than parsed pilotid)
                if harvester.get('stdout'):
                    log_urls['pilot_stdout'] = harvester['stdout']
                if harvester.get('stderr'):
                    log_urls['pilot_stderr'] = harvester['stderr']
                if harvester.get('batchlog'):
                    log_urls['batch_log'] = harvester['batchlog']
    except Exception as e:
        logger.error(f"study_job harvester query failed: {e}")
        # Non-fatal

    # 4. Task context (parent task name and status)
    task_info = None
    jeditaskid = job.get('jeditaskid')
    if jeditaskid:
        task_sql = f"""
            SELECT "jeditaskid", "taskname", "status", "username", "errordialog",
                   "failurerate", "workinggroup", "eventservice", "splitrule"
            FROM "{PANDA_SCHEMA}"."jedi_tasks"
            WHERE "jeditaskid" = %s
        """
        try:
            with conn.cursor() as cursor:
                cursor.execute(task_sql, [jeditaskid])
                trow = cursor.fetchone()
                if trow:
                    tcols = ['jeditaskid', 'taskname', 'status', 'username',
                             'errordialog', 'failurerate', 'workinggroup',
                             'eventservice', 'splitrule']
                    task_info = row_to_dict(trow, tcols)
                    task_info = {k: v for k, v in task_info.items() if v is not None}
                    _apply_effective_owners([task_info], 'username')
        except Exception as e:
            logger.error(f"study_job task query failed: {e}")

    # A link is shown only where the file can be. Harvester uploads a
    # worker's stdout alone to the PanDA server cache, which the server
    # purges after seven days (copyArchive.py); the stderr and batch-log
    # variants synthesized above never exist there. A condor log on the
    # submit host is copied when the job ends.
    # Our copy of the harvester's stdout, for a cache-stdout queue: read
    # before the live link is judged, since the copy outlives the cache
    # (monitor_app.harvester_stdout).
    harvester_copy = None
    if '/cache/' in str(log_urls.get('pilot_stdout') or ''):
        try:
            from monitor_app import harvester_stdout
            copy = harvester_stdout.stored(pandaid, job.get('jeditaskid'))
        except Exception as exc:  # noqa: BLE001
            logger.warning('harvester stdout copy unreadable for %s: %s', pandaid, exc)
            copy = None
        if copy:
            harvester_copy = {k: copy[k] for k in ('status', 'bytes', 'captured_at', 'source')}
            if copy['status'] == 'failed':
                harvester_copy['reason'] = copy['body'].strip().splitlines()[0] if copy['body'] else ''
    kept, pruned_note = _prune_dead_log_urls(job, log_urls)
    dead_log_urls = sorted(set(log_urls.values()) - set(kept.values()))
    log_urls = kept
    if pruned_note:
        log_urls_note = f"{log_urls_note} {pruned_note}".strip()

    # Assemble result
    result = {
        "pandaid": pandaid,
        "job": job,
        "job_record": full_job,
        "files": files,
        "log_urls": log_urls,
        # Links the page must not draw anywhere else either (the pilot id,
        # the harvester record): the file behind them is gone or never was.
        "dead_log_urls": dead_log_urls,
    }
    if log_urls_note:
        result["log_urls_note"] = log_urls_note
    if harvester_copy:
        result["harvester_stdout"] = harvester_copy

    if log_file:
        result["log_file"] = log_file

    if harvester:
        result["harvester"] = harvester

    # Batch-layer reasons reach us cut to a length by the layers above
    # (harvester to 256 of its own accord, then PanDA's 250- and
    # 300-character columns), so a stored diag routinely ends mid-clause
    # with the operative cause gone. When asked, read the condor event
    # log the harvester keeps — the authority, and open inside SCDF —
    # and report the reasons whole, naming each stored field that was cut.
    if include_batch_reason:
        # The captured copy first: it is what a parser improvement can be
        # re-run against, and the source keeps only about eighteen days.
        # A job captured before this ran falls back to the live fetch.
        from monitor_app import batch_records
        record = batch_records.stored(pandaid)
        if record and record['status'] == 'captured':
            events = parse_condor_log(record['body'], source=record['path'])
            events['captured'] = {'path': record['path'],
                                  'bytes': record['bytes'],
                                  'day': record['day']}
        elif record:
            events = {'source': record['path'],
                      'error': f"Capture failed: {record['body'].strip()}"}
        elif include_batch_reason == 'fetch':
            # Only ever on an explicit ask, never in a render: this reaches
            # the harvester's log host over the network. A page shows what
            # the capture holds and offers the fetch as an action.
            events = condor_log_events(
                (harvester or {}).get('batchlog') or log_urls.get('batch_log'))
        else:
            source = ((harvester or {}).get('batchlog')
                      or log_urls.get('batch_log') or '')
            events = {'source': source,
                      'error': batch_records.why_absent(
                          job, has_batchlog=bool(source))}
        if events:
            result['batch_record'] = events

    if task_info:
        result["task"] = task_info

    # Event Service facts beside the record: one query on jedi_events,
    # keyed by task and jobset, only for a job the flag marks as ES.
    event_service = event_service_for_job(job, task_info)
    if event_service:
        result["event_service"] = event_service

    payload_report = _payload_report(conn, pandaid)
    if payload_report:
        result["payload_report"] = payload_report

    # Official PanDA monitoring page URL.
    result["monitor_url"] = f"https://pandamon01.sdcc.bnl.gov/job?pandaid={pandaid}"

    # 5. Log analysis for failure-adjacent statuses. 'closed' covers
    # lost-heartbeat (pilot killed at slot boundary before reporting back);
    # its pilot log on NERSC CFS is the only window into what happened.
    # It waits for the log's fetch, and may read the pilot log from another
    # host, so never in a page render: a page that waits on another host is
    # a page that hangs when that host is slow, and no template reads this.
    # The MCP study tool and the inventory sync, which are not renders,
    # keep it.
    jobstatus = job.get('jobstatus', '')
    if include_log_analysis and jobstatus in ('failed', 'holding', 'cancelled', 'closed'):
        try:
            from askpanda_atlas.log_analysis_impl import (
                _select_log_filename, extract_log_excerpt, classify_failure,
            )
            log_filename = _select_log_filename(job)
            jeditaskid = job.get('jeditaskid')
            # A holding job's log has no replica until the server registers it.
            if jobstatus == 'holding':
                log_reason = 'the job is holding; its log is not registered yet'
            else:
                _, log_reason = payload_logs.ensure_cached(
                    log_file, jeditaskid, pandaid, wait=log_wait)
            log_text = payload_logs.member_text(jeditaskid, pandaid, log_filename)
            log_source = 'rucio'

            # Fallback: fetch pilot log directly from its URL (NERSC portal for
            # Perlmutter, Harvester-published URL elsewhere).
            if not log_text:
                direct_url = (
                    log_urls.get('pilot_stdout')
                    or (harvester or {}).get('stdout')
                )
                if direct_url:
                    import requests as _requests
                    try:
                        resp = _requests.get(
                            direct_url, timeout=30, verify=False,
                        )
                        if resp.status_code == 200 and resp.text:
                            # The worker's pilot log, which holds every job
                            # the pilot ran: this job's part only.
                            log_text = pilot_log_section(resp.text, pandaid)
                            log_source = (
                                'nersc_portal'
                                if 'portal.nersc.gov' in direct_url
                                else 'harvester'
                            )
                    except Exception as exc:
                        logger.warning("Direct log fetch failed: %s", exc)

            if log_text:
                piloterrorcode = int(job.get('piloterrorcode') or 0)
                piloterrordiag = str(job.get('piloterrordiag') or '')
                excerpt = extract_log_excerpt(
                    log_text, log_filename, piloterrorcode, piloterrordiag
                )
                failure_type = classify_failure(job, excerpt)
                result['log_analysis'] = {
                    'failure_type': failure_type,
                    'log_filename': log_filename,
                    'log_source': log_source,
                    'log_excerpt': excerpt,
                    'log_available': True,
                }
            else:
                result['log_analysis'] = {
                    'log_available': False,
                    'log_filename': log_filename,
                    'log_reason': log_reason or f'the log holds no {log_filename}',
                }
        except Exception as e:
            logger.error(f"study_job log analysis failed: {e}")
            result['log_analysis'] = {'error': str(e)}

    return result


# ── Event Service ────────────────────────────────────────────────────────────

ES_RANGE_ROW_CAP = 60
ES_SNAPSHOT_STALE_S = 600  # Two five-minute collection intervals.


def es_events_per_range(splitrule):
    """The task's events per range, from its split rule.

    JEDI writes ``nEventsPerWorker`` into ``jedi_tasks.splitrule`` as
    ``ES=<n>`` (``NE=100,ES=10,...``), which spares the taskparams JSON. A
    fine-grained task has no ES= term; with our server's local
    ``nEventsPerFineGrainedRange`` it carries ``FR=<n>`` instead.
    """
    m = (re.search(r'(?:^|,)ES=(\d+)', splitrule or '')
         or re.search(r'(?:^|,)FR=(\d+)', splitrule or ''))
    return int(m.group(1)) if m else None


def _es_range_query(conn, where_sql, params, cap, consumer_ids=None):
    """Ranges from jedi_events under one WHERE, read with the table's two
    kinds of row told apart.

    A range is one (file, process id) span of events. The server keeps a
    row for it keyed by the JOBSET id: the bookkeeping row, whose status
    is the range's disposition and whose attemptnr counts down. Each
    consumer that takes the range adds a row keyed by its own PanDA id:
    the attempt row, whose status and error code are that attempt's
    outcome (task 39577, 2026-09-09: ten ranges, ten jobset rows
    cancelled with 9 attempts left, ten consumer rows failed with pilot
    error 1220). ``consumer_ids`` names the PanDA ids that are consumers;
    every other id is a jobset. Without it every row reads as an attempt.

    Returns totals, the distinct ranges, events requested and done (a
    range is done when any row of it is), the bookkeeping counts by
    status, the attempt counts by status and error code, and the first
    ``cap`` rows. The pilot names a range
    ``<task>-<pandaid>-<file>-<process>-<attempt>`` (task_event_module.py
    decomposes it in that order); the same string is composed here for
    reading pilot logs against the record.

    The counts are made in the database and only the ``cap`` rows are
    read: a fine-grained task holds a row per event range and attempt,
    20 million for task 42226, whose task page timed out reading them all
    (2026-11-29).
    """
    table = f'"{PANDA_SCHEMA}"."jedi_events"'
    every = consumer_ids is None
    ids = sorted(set(int(i) for i in consumer_ids)) if not every else []
    consumer_sql = 'TRUE' if every else '"pandaid" = ANY(%s)'
    consumer_params = [] if every else [ids]
    span_sql = ('CASE WHEN "def_min_eventid" IS NOT NULL AND "def_max_eventid" IS NOT NULL '
                'THEN "def_max_eventid" - "def_min_eventid" + 1 ELSE 0 END')
    done_sql = ', '.join(str(int(s)) for s in ES_RANGE_DONE)
    # One row per range: its span, whether any row of it is done, and the
    # row under its latest jobset. A successor consumer gets its own jobset
    # with its own copy of the bookkeeping rows, so a range's current state
    # is that row; the range counts are taken over those, one per range.
    # The latest row is the largest of (pandaid, status, attemptnr) packed
    # into one integer, a plain MAX with no sort within the range: status
    # below 1000, attemptnr from 0 to 998 stored plus one, 0 for none.
    ranges_sql = f"""
        WITH r AS (
            SELECT MAX({span_sql}) AS span,
                   BOOL_OR("status" IN ({done_sql})) AS done,
                   MAX("pandaid"::bigint * 1000000 + "status" * 1000
                       + COALESCE("attemptnr" + 1, 0))
                       FILTER (WHERE NOT ({consumer_sql})) AS latest
            FROM {table} WHERE {where_sql}
            GROUP BY "fileid", "job_processid"),
        b AS (
            SELECT done, MOD(latest, 1000000) / 1000 AS bk_status,
                   NULLIF(MOD(latest, 1000), 0) - 1 AS bk_attempt
            FROM r WHERE latest IS NOT NULL)
        SELECT 'totals', NULL::bigint, COUNT(*), COALESCE(SUM(span), 0),
               COALESCE(SUM(CASE WHEN done THEN span ELSE 0 END), 0)
        FROM r
        UNION ALL
        SELECT 'bookkeeping', bk_status, COUNT(*), MIN(bk_attempt), MAX(bk_attempt)
        FROM b
        -- A completed successor owns the range now. An earlier jobset's
        -- cancelled copy is history, not a cancellation of the saved work.
        WHERE NOT (bk_status = 4 AND done)
        GROUP BY bk_status
    """
    attempts_sql = f"""
        SELECT "status", "error_code", COUNT(*), MIN("attemptnr"), MAX("attemptnr")
        FROM {table} WHERE ({where_sql}) AND {consumer_sql}
        GROUP BY "status", "error_code"
    """
    ids_sql = f'SELECT "pandaid", COUNT(*) FROM {table} WHERE {where_sql} GROUP BY "pandaid"'
    rows_sql = f"""
        SELECT "jeditaskid", "pandaid", "fileid", "job_processid", "status",
               "def_min_eventid", "def_max_eventid", "processed_upto_eventid",
               "attemptnr", "error_code", "error_diag"
        FROM {table}
        WHERE {where_sql}
        ORDER BY "pandaid", "job_processid"
        LIMIT %s
    """
    consumer_set = set(ids)

    def _count(status, ecode, n, amin, amax):
        return {'status': status, 'label': ES_RANGE_STATUS.get(status, str(status)),
                'error_code': ecode, 'n': int(n), 'attempts_min': amin, 'attempts_max': amax}

    distinct = events_requested = events_done = 0
    range_counts, attempt_counts, rows = [], [], []
    total = 0
    consumers, jobsets = set(), set()
    with conn.cursor() as cursor:
        cursor.execute(ranges_sql, consumer_params + list(params))
        for kind, status, n, a, b in cursor.fetchall():
            if kind == 'totals':
                distinct, events_requested, events_done = int(n), int(a), int(b)
            else:
                range_counts.append(_count(int(status), None, n,
                                           None if a is None else int(a),
                                           None if b is None else int(b)))
        cursor.execute(attempts_sql, list(params) + consumer_params)
        for status, ecode, n, amin, amax in cursor.fetchall():
            attempt_counts.append(_count(status, ecode, n, amin, amax))
        cursor.execute(ids_sql, list(params))
        for pid, n in cursor.fetchall():
            total += int(n)
            (consumers if every or pid in consumer_set else jobsets).add(pid)
        if cap:
            cursor.execute(rows_sql, list(params) + [int(cap)])
            for (taskid, pid, fileid, procid, status, emin, emax, upto,
                 attempt, ecode, ediag) in cursor.fetchall():
                is_consumer = every or pid in consumer_set
                span = (emax - emin + 1) if emin is not None and emax is not None else 0
                rows.append({
                    'range_id': f'{taskid}-{pid}-{fileid}-{procid}-{attempt}',
                    'keyed': 'consumer' if is_consumer else 'jobset',
                    'pandaid': pid,
                    'process': procid,
                    'status': status,
                    'label': ES_RANGE_STATUS.get(status, str(status)),
                    'first_event': emin,
                    'last_event': emax,
                    'events': span,
                    'processed_upto': upto,
                    'attempts_left': attempt,
                    'error_code': ecode,
                    'error_diag': ediag,
                })
    return {
        'total': total,
        'ranges': distinct,
        'consumers': len(consumers),
        'jobsets': sorted(jobsets),
        'events_requested': events_requested,
        'events_done': events_done,
        'range_counts': sorted(range_counts, key=lambda c: c['status']),
        'attempt_counts': sorted(attempt_counts,
                                 key=lambda c: (c['status'], c['error_code'] or 0)),
        'rows': rows,
        'truncated': bool(cap) and total > len(rows),
        'cap': cap,
    }


def event_service_ranges(jeditaskid, pandaid, jobsetid=None, cap=ES_RANGE_ROW_CAP):
    """One job's ranges. ``jedi_events.pandaid`` holds the consumer's
    jobset id, not its own PanDA id (the 2026-09-09 probes: 2722536 for
    job 2722535), so the rows are keyed by task and by either id."""
    conn = connections['panda']
    ids = [int(pandaid)]
    if jobsetid and int(jobsetid) != int(pandaid):
        ids.append(int(jobsetid))
    marks = ', '.join(['%s'] * len(ids))
    try:
        return _es_range_query(
            conn, f'"jeditaskid" = %s AND "pandaid" IN ({marks})',
            [int(jeditaskid), *ids], cap, consumer_ids=[int(pandaid)])
    except Exception as e:
        logger.error(f"event_service_ranges failed for job {pandaid}: {e}")
        return {'error': str(e)}


def event_service_task_summary(jeditaskid, consumer_ids=None, cap=0):
    """The task's ranges across all its consumers: counts by status and
    events done against requested. ``consumer_ids`` are the task's job
    ids, which tell the attempt rows from the jobset bookkeeping rows.
    No rows by default."""
    conn = connections['panda']
    try:
        return _es_range_query(conn, '"jeditaskid" = %s', [int(jeditaskid)], cap,
                               consumer_ids=consumer_ids)
    except Exception as e:
        logger.error(f"event_service_task_summary failed for task {jeditaskid}: {e}")
        return {'error': str(e)}


def es_verdict(job):
    """The server's Event Service disposition of a job, when it made one:
    the es_* substatus and the taskbuffer code in the ES band with its
    meaning (panda-server ErrorCode.py)."""
    sub = str(job.get('jobsubstatus') or '')
    code = job.get('taskbuffererrorcode')
    try:
        code = int(code) if code is not None else None
    except (TypeError, ValueError):
        code = None
    meaning = ES_TASKBUFFER_CODES.get(code)
    if sub in FG_SUBSTATUS:
        # A fine-grained job's disposition is its substatus alone.
        return {'substatus': sub, 'code': None, 'meaning': FG_SUBSTATUS[sub],
                'diag': None, 'ok': sub == 'fg_done'}
    if not sub.startswith('es_') and meaning is None:
        return None
    return {
        'substatus': sub or None,
        'code': code if meaning else None,
        'meaning': meaning,
        'diag': job.get('taskbuffererrordiag') if meaning else None,
        'ok': False,
    }


def seconds_per_event(taskname, queue, days=14):
    """The measured cost of an event of one production configuration on
    one queue: over the finished production jobs of the task name (a
    prefix: the configuration's tasks and their residuals) on the queue
    in the window, the median of each job's wall over its own event
    count (the payload's count in the job record). The node harness's
    unit size follows from it (swf-epicprod NODE_EVENT_DISPATCHER.md):
    the loss quantum over the seconds per event. No measurement, no
    number: ``jobs`` is 0 and ``s_per_event`` None."""
    sql = f"""
        SELECT COUNT(*),
               percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (j."endtime" - j."starttime"))),
               percentile_cont(0.5) WITHIN GROUP (ORDER BY j."nevents"),
               percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (j."endtime" - j."starttime")) / j."nevents")
        FROM "{PANDA_SCHEMA}"."jobsarchived4" j
        JOIN "{PANDA_SCHEMA}"."jedi_tasks" t ON t."jeditaskid" = j."jeditaskid"
        WHERE t."taskname" LIKE %s AND j."computingsite" = %s
          AND j."jobstatus" = 'finished' AND j."nevents" > 0
          AND j."processingtype" = 'epicproduction'
          AND j."modificationtime" > NOW() - INTERVAL %s
    """
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(sql, [f'{taskname}%', queue, f'{int(days)} days'])
            n, med_s, med_events, med_spe = cursor.fetchone()
    except Exception as e:
        logger.error(f"seconds_per_event failed for {taskname} on {queue}: {e}")
        return {'error': str(e)}
    return {'task': taskname, 'queue': queue, 'days': int(days), 'jobs': int(n or 0),
            'median_wall_s': round(float(med_s), 1) if med_s is not None else None,
            'median_events': round(float(med_events), 1) if med_events is not None else None,
            's_per_event': round(float(med_spe), 3) if med_spe is not None else None}


def _median(values):
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    mid = len(vals) // 2
    return round(vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2, 1)


def task_harness_rollup(jeditaskid, limit=2000):
    """What the node harness reported across a task's Event Service
    jobs: the jobs with a report, their slots, the units done and failed
    with their events, the unit wall's middle and tail and the seconds
    an event costs (unit wall over its events), the closes with their
    events and wall, and every job's untaken-at-deadline mark. From the
    job reports in the metatable or filed harness snapshots, capped at ``limit``
    jobs; None when no job of the task carries a harness report. Never
    raises: one card on a page."""
    conn = connections['panda']
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                f'SELECT j."pandaid", m."metadata", j."starttime", j."endtime", '
                f'j."jobstatus", j."actualcorecount", j."corecount", j."piloterrorcode" FROM ('
                f'SELECT "pandaid", "starttime", "endtime", "jobstatus", "actualcorecount", "corecount", "piloterrorcode" '
                f'FROM "{PANDA_SCHEMA}"."jobsactive4" WHERE "jeditaskid" = %s UNION '
                f'SELECT "pandaid", "starttime", "endtime", "jobstatus", "actualcorecount", "corecount", "piloterrorcode" '
                f'FROM "{PANDA_SCHEMA}"."jobsarchived4" WHERE "jeditaskid" = %s) j '
                f'LEFT JOIN "{PANDA_SCHEMA}"."metatable" m ON j."pandaid" = m."pandaid" '
                f'ORDER BY j."pandaid" DESC LIMIT %s',
                [int(jeditaskid), int(jeditaskid), int(limit)])
            rows = cursor.fetchall()
    except Exception as e:
        logger.error(f"harness rollup query failed for task {jeditaskid}: {e}")
        return None
    from ..es_plot import slot_plot_svg
    from ..models import EpicProdJob
    try:
        filed = dict(EpicProdJob.objects.filter(
            pandaid__in=[row[0] for row in rows]).values_list('pandaid', 'data'))
    except Exception as exc:
        logger.error('harness snapshot lookup failed for task %s: %s', jeditaskid, exc)
        filed = {}
    jobs = 0
    slots = []
    unit_walls, unit_events, spe = [], [], []
    done = failed = events_done = 0
    closes, close_walls, close_events, close_failed = 0, [], 0, 0
    close_saved, close_unfinished = 0, 0
    deadline_marks = 0
    busy_s = allocated_s = 0.0
    heads, tails = [], []
    plots = []
    seen = set()
    for pandaid, raw, jstart, jend, status, actual_cores, cores, pilot_error in rows:
        if pandaid in seen:
            continue
        seen.add(pandaid)
        try:
            metadata = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError):
            continue
        es = metadata.get('es') if isinstance(metadata, dict) else None
        if not isinstance(es, dict) or es.get('shipped_closes'):
            # No report, or one whose shipped closes' units are in the store
            # only: the filed record, joined whole (es_records.load).
            record = ((filed.get(pandaid) or {}).get('es_record') or {}).get('record')
            es = es_record_report(record, status, loss_confirmed=pilot_error == 1256) or es
        if not isinstance(es, dict):
            continue
        jobs += 1
        # The slots' occupancy of this job, for the task's total and the
        # newest jobs' plots.
        tl = es_slot_timeline({'starttime': jstart, 'endtime': jend,
                               'actualcorecount': actual_cores, 'corecount': cores}, es)
        if tl:
            busy_s += tl['busy_s']
            allocated_s += tl['allocated_s']
            if tl.get('head_idle_s') is not None:
                heads.append(tl['head_idle_s'])
                tails.append(tl['tail_idle_s'])
            if len(plots) < 8:
                plots.append({'pandaid': int(pandaid), 'timeline': tl, 'svg': slot_plot_svg(tl)})
        if es.get('slots'):
            slots.append(int(es['slots']))
        if es.get('untaken_at_deadline'):
            deadline_marks += 1
        completed = ((es.get('ranges_done') or []) + (es.get('ranges_awaiting_close') or [])
                     + (es.get('ranges_unshipped') or []))
        for u in completed:
            if not isinstance(u, dict):
                continue
            done += 1
            ev = int(u.get('events_reconstructed') or u.get('events') or 0)
            events_done += ev
            w = u.get('wall_s')
            if w is not None:
                unit_walls.append(float(w))
                unit_events.append(ev)
                if ev:
                    spe.append(float(w) / ev)
        failed += len(es.get('ranges_failed') or [])
        for c in es.get('closes') or []:
            if not isinstance(c, dict):
                continue
            closes += 1
            if c.get('ok'):
                close_saved += 1
                close_events += int(c.get('events') or 0)
            elif c.get('running'):
                close_unfinished += 1
            elif not c.get('running'):
                close_failed += 1
            if not c.get('running') and c.get('wall_s') is not None:
                close_walls.append(float(c['wall_s']))
    if not jobs:
        return None
    walls = sorted(unit_walls)
    return {
        'jobs': jobs, 'slots_min': min(slots) if slots else None, 'slots_max': max(slots) if slots else None,
        'units_done': done, 'units_failed': failed, 'events_done': events_done,
        'unit_events_median': _median(unit_events),
        'unit_wall_median_s': _median(unit_walls),
        'unit_wall_p90_s': round(walls[min(len(walls) - 1, int(0.9 * len(walls)))], 1) if walls else None,
        's_per_event_median': round(_median(spe), 2) if spe else None,
        'closes': closes, 'closes_failed': close_failed, 'close_events': close_events,
        'closes_saved': close_saved, 'closes_unfinished': close_unfinished,
        'close_wall_median_s': _median(close_walls),
        'deadline_marks': deadline_marks,
        'capped': len(rows) >= limit,
        # The slots' occupancy over the task: slot-time busy of allocated,
        # and the typical idle head and tail of a job.
        'busy_s': round(busy_s, 1), 'allocated_s': round(allocated_s, 1),
        'busy_fraction': round(busy_s / allocated_s, 3) if allocated_s else None,
        'head_idle_median_s': _median(heads), 'tail_idle_median_s': _median(tails),
        'plots': plots,
    }


def es_slot_timeline(job, es):
    """The slot occupancy of one Event Service job for the plot: each
    slot's units as intervals on the job's own clock (seconds from the
    pilot's start of the job), the closes, the harness's span, and the
    accounting: slot-seconds allocated (slots times the job's wall),
    slot-seconds busy (the units' wall), the head before the first unit
    and the tail after the last, per slot. A unit's slot comes from the
    record (payload 0.21.4); an older record is laid out greedily onto
    lanes, which is what the slots did since each runs one unit at a
    time. None when the job has no start and end."""
    from ..es_timing import unit_segments, phase_totals, turnaround, member_segments
    from ..es_timing import pooled as es_pooled, epoch as es_epoch
    start, end = job.get('starttime'), job.get('endtime')
    if es.get('observed_at') and (not end or es.get('live') or es.get('incomplete')):
        end = datetime_from_epoch(es['observed_at'])
    if not start or not end:
        return None
    from datetime import datetime, timezone as _tz

    def epoch(t):
        if isinstance(t, str):
            t = parse_datetime(t)
        if t is None:
            return None
        if t.tzinfo is None:
            t = t.replace(tzinfo=_tz.utc)
        return t.timestamp()

    t0, t1 = epoch(start), epoch(end)
    if t0 is None or t1 is None or t1 <= t0:
        return None
    # A job whose node was taken away ends at the cut, not when PanDA
    # later gave up on its heartbeat.
    cut = (es.get('preempted') or {}).get('at')
    if cut and (es.get('preempted') or {}).get('real'):
        # A reaped job can retain an endtime from its last heartbeat,
        # earlier than payload activity independently shipped afterward.
        t1 = float(cut)
    nslots = int(es.get('slots') or 0) or 1
    found = []
    for status, key in (('done', 'ranges_done'), ('failed', 'ranges_failed'),
                        ('interrupted', 'ranges_interrupted'), ('unshipped', 'ranges_unshipped'),
                        ('running', 'ranges_running'), ('awaiting', 'ranges_awaiting_close')):
        for u in es.get(key) or []:
            if not isinstance(u, dict) or u.get('started_at') is None:
                continue
            us = float(u['started_at'])
            ue = float(u.get('ended_at') or (us + float(u.get('wall_s') or 0)))
            found.append((status, u, us, ue))
    # A reconstruction on a shared pool member runs off the unit's core. Under
    # asynchronous reconstruction the slot takes its next unit as soon as the
    # simulation ends, so a pooled unit holds its core until the next unit on
    # the same slot starts; a slot's last unit, until its simulation ended.
    by_slot = {}
    for item in found:
        by_slot.setdefault(item[1].get('slot'), []).append(item)
    asynchronous = False
    for items in by_slot.values():
        items.sort(key=lambda item: item[2])
        asynchronous |= any(es_pooled(a[1]) and b[2] < a[3] - 1 for a, b in zip(items, items[1:]))
    core_end = {}
    for items in by_slot.values():
        for item, following in zip(items, items[1:] + [None]):
            status, u, us, ue = item
            end = ue
            if asynchronous and es_pooled(u):
                simulated = es_epoch((u.get('simulation') or {}).get('ended_at')) or ue
                end = min(ue, following[2]) if following else min(ue, max(us, simulated))
            core_end[id(u)] = end
    units, member_units = [], {}
    for status, u, us, ue in found:
        end = core_end[id(u)]
        units.append({'unit_id': u.get('unit_id'), 'status': status,
                      'start_s': us - t0, 'end_s': end - t0,
                      'events': int(u.get('events_reconstructed') or u.get('events') or 0),
                      'segments': unit_segments(dict(u, ended_at=end), t0, t1,
                                                without_reconstruction=es_pooled(u)),
                      'slot': u.get('slot'), 'close': u.get('close')})
        if es_pooled(u):
            parts = member_segments(u, t0, t1)
            if parts:
                reconstruction = u['reconstruction']
                member_units.setdefault(int(reconstruction['pool_member']), []).append({
                    'unit_id': u.get('unit_id'), 'status': status, 'events': 0,
                    'reconstructed': int(u.get('events_reconstructed') or 0),
                    'start_s': parts[0]['start_s'], 'end_s': parts[-1]['end_s'], 'segments': parts,
                    'close': u.get('close'),
                    'title': (f"{u.get('unit_id')}: reconstruction of {int(u.get('events_reconstructed') or 0)} "
                              f"events from core {u.get('slot')} on member {reconstruction['pool_member']}, "
                              f"{float(reconstruction.get('pool_wait_s') or 0):.1f} s waiting for the member")})
    units.sort(key=lambda u: u['start_s'])
    lanes = {}
    if all(u['slot'] is not None for u in units) and units:
        for u in units:
            lanes.setdefault(int(u['slot']), []).append(u)
    else:
        # Greedy lanes: a unit takes the first lane free at its start.
        free_at = []
        for u in units:
            lane = next((i for i, t in enumerate(free_at) if t <= u['start_s'] + 0.5), None)
            if lane is None:
                lane = len(free_at)
                free_at.append(0.0)
            free_at[lane] = u['end_s']
            lanes.setdefault(lane, []).append(u)
    for i in range(nslots):
        lanes.setdefault(i, [])
    closes = []
    for c in es.get('closes') or []:
        if isinstance(c, dict) and c.get('started_at') is not None:
            cs = float(c['started_at'])
            closes.append({'index': c.get('index'), 'ok': bool(c.get('ok')), 'running': bool(c.get('running')),
                           'start_s': cs - t0,
                           'end_s': float(c.get('ended_at') or (cs + float(c.get('wall_s') or 0))) - t0})
    wall = t1 - t0
    busy = sum(u['end_s'] - u['start_s'] for u in units)
    allocated = wall * max(nslots, len(lanes))
    slot_rows = []
    for i in sorted(lanes):
        us = lanes[i]
        slot_rows.append({
            'index': i, 'units': us,
            'busy_s': round(sum(u['end_s'] - u['start_s'] for u in us), 1),
            'head_idle_s': round(us[0]['start_s'], 1) if us else round(wall, 1),
            'tail_idle_s': round(wall - us[-1]['end_s'], 1) if us else 0.0,
        })
    harness = None
    if es.get('started_at'):
        harness = {'start_s': float(es['started_at']) - t0,
                   'end_s': (float(es['ended_at']) - t0) if es.get('ended_at') else None}
    timing = phase_totals(units)
    # Pool members' lanes follow the cores' and count apart from them: the
    # members run on the node's spare hardware threads, not the job's cores.
    member_rows = []
    for member in sorted(member_units):
        mu = sorted(member_units[member], key=lambda u: u['start_s'])
        member_rows.append({'index': member, 'label': f'reco {member}', 'units': mu,
                            'right_text': f"{sum(u['reconstructed'] for u in mu if u['status'] == 'done'):,} ev"})
    members = phase_totals([u for row in member_rows for u in row['units']]) if member_rows else {}
    return {
        'wall_s': round(wall, 1), 'slots': max(nslots, len(lanes)),
        **timing, **turnaround(lanes.values()),
        'saved_processing_fraction': (round(timing['saved_processing_s'] / allocated, 3)
                                      if allocated and timing['measured_units'] else None),
        'members': len(member_rows),
        'member_processing_s': members.get('processing_s'),
        'member_saved_processing_s': members.get('saved_processing_s'),
        'member_initialization_s': members.get('initialization_s'),
        # The cores the batch job holds, which may exceed the cores it works
        # (npps0: 6 of 8, a memory limit).
        'cores_allocated': int(job.get('actualcorecount') or job.get('corecount') or 0) or None,
        'rows': slot_rows + member_rows, 'closes': closes, 'harness': harness,
        'busy_s': round(busy, 1), 'allocated_s': round(allocated, 1),
        'busy_fraction': round(busy / allocated, 3) if allocated else None,
        'head_idle_s': round(min(r['head_idle_s'] for r in slot_rows), 1) if slot_rows else None,
        'tail_idle_s': round(min(r['tail_idle_s'] for r in slot_rows), 1) if slot_rows else None,
        'lanes_from_record': all(u['slot'] is not None for u in units) and bool(units),
        'cut_s': round(float(cut) - t0, 1) if cut else None,
        'cut_real': bool((es.get('preempted') or {}).get('real')),
        'live': bool(es.get('live')),
        'incomplete': bool(es.get('incomplete')),
        'normal_end': bool(es.get('ended_at')),
        'observed_at': datetime_from_epoch(es['observed_at']).isoformat() if es.get('observed_at') else None,
        'snapshot_stale': bool(es.get('live') and es.get('observed_at') and
                               timezone.now().timestamp() - float(es['observed_at']) > ES_SNAPSHOT_STALE_S),
        'compact_lanes': nslots > 64,
    }


def datetime_from_epoch(value):
    """An aware UTC timestamp from a harness clock reading."""
    from datetime import datetime, timezone as _tz
    return datetime.fromtimestamp(float(value), _tz.utc)


_PILOT_TASK_RE = re.compile(r'(?:pilotlog-task|-task)(\d+)')


def allocation_timeline(harvesterid, workerid):
    """The occupancy of one batch allocation (a harvester worker): every
    PanDA job its pilots ran, as bars on the allocation's own clock, in the
    shape es_slot_timeline gives an Event Service job, so the one renderer
    (es_plot.slot_plot_svg) draws both. A lane is a pilot, the jobs it ran
    one after another; a job is green finished, red failed, light yellow
    when the batch job ended under it (taskbuffer 300, its work lost). The
    clock is the worker's batch start to its end; when the harvester's
    worker record has aged out of PanDA (a three-month window) the jobs'
    own first start and last end stand in, and the timeline says so.

    A lane's pilot comes from the Perlmutter log listing captured off the
    request path (the srun task index in the file names) when every job
    has one; otherwise jobs are laid out greedily, which leaves the
    occupancy unchanged. Returns {'error': ...} on a failed read and None
    when the worker ran no job."""
    conn = connections['panda']
    wcols = ['harvesterid', 'workerid', 'computingsite', 'status', 'batchid',
             'submittime', 'starttime', 'endtime', 'ncore', 'njobs',
             'resourcetype', 'diagmessage', 'stdout']
    jcols = ['pandaid', 'jeditaskid', 'jobstatus', 'computingsite', 'starttime',
             'endtime', 'corecount', 'nevents', 'piloterrorcode', 'exeerrorcode',
             'transexitcode', 'taskbuffererrorcode', 'superrorcode']
    jsel = ', '.join(f'j."{c}"' for c in jcols)
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                f'SELECT {", ".join(chr(34) + c + chr(34) for c in wcols)} '
                f'FROM "{PANDA_SCHEMA}"."harvester_workers" '
                f'WHERE "harvesterid" = %s AND "workerid" = %s',
                [harvesterid, int(workerid)])
            wrow = cursor.fetchone()
            cursor.execute(
                f'SELECT {jsel} FROM "{PANDA_SCHEMA}"."harvester_rel_jobs_workers" r '
                f'JOIN "{PANDA_SCHEMA}"."jobsarchived4" j ON j."pandaid" = r."pandaid" '
                f'WHERE r."harvesterid" = %s AND r."workerid" = %s '
                f'UNION ALL '
                f'SELECT {jsel} FROM "{PANDA_SCHEMA}"."harvester_rel_jobs_workers" r '
                f'JOIN "{PANDA_SCHEMA}"."jobsactive4" j ON j."pandaid" = r."pandaid" '
                f'WHERE r."harvesterid" = %s AND r."workerid" = %s',
                [harvesterid, int(workerid), harvesterid, int(workerid)])
            jrows = cursor.fetchall()
    except Exception as e:
        logger.error(f"allocation timeline query failed for {harvesterid}/{workerid}: {e}")
        return {'error': f'PanDA database read failed: {e}'}
    worker = dict(zip(wcols, wrow)) if wrow else None
    if worker is None:
        # PanDA drops the row after three months; our nightly copy keeps it
        # (monitor_app.worker_records).
        from ..worker_records import worker_row
        try:
            copy = worker_row(harvesterid, workerid)
        except Exception as e:
            logger.error(f"worker record copy unreadable for {harvesterid}/{workerid}: {e}")
            copy = None
        if copy:
            worker = {k: copy.get(k) for k in wcols}
            worker['from_copy'] = True
    jobs = [dict(zip(jcols, r)) for r in jrows]
    if not jobs:
        return None

    def epoch(t):
        if t is None:
            return None
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt_timezone.utc)
        return t.timestamp()

    now = timezone.now().timestamp()
    started = [j for j in jobs if j['starttime'] is not None]
    never_started = len(jobs) - len(started)
    bounds_from_jobs = not (worker and worker.get('starttime'))
    if not bounds_from_jobs:
        t0 = epoch(worker['starttime'])
        t1 = epoch(worker['endtime']) if worker.get('endtime') else now
    elif started:
        t0 = min(epoch(j['starttime']) for j in started)
        t1 = max(epoch(j['endtime']) if j['endtime'] else now for j in started)
    else:
        t0 = t1 = None
    wall = (t1 - t0) if (t0 is not None and t1 is not None) else 0.0

    units = []
    counts = {'done': 0, 'failed': 0, 'interrupted': 0, 'running': 0}
    core_s = {'done': 0.0, 'failed': 0.0, 'interrupted': 0.0, 'running': 0.0}
    tasks = {}
    for j in started:
        js = epoch(j['starttime'])
        je = epoch(j['endtime']) if j['endtime'] else now
        if j['jobstatus'] == 'finished':
            status = 'done'
        elif j['jobstatus'] in ('failed', 'cancelled', 'closed'):
            status = 'interrupted' if j.get('taskbuffererrorcode') == 300 else 'failed'
        else:
            status = 'running'
        s, e = max(0.0, js - t0), min(wall, je - t0)
        if e < s:
            e = s
        cores = int(j.get('corecount') or 1)
        counts[status] += 1
        core_s[status] += (e - s) * cores
        errs = [f'{name} {j[key]}' for name, key in (
                    ('pilot', 'piloterrorcode'), ('taskbuffer', 'taskbuffererrorcode'),
                    ('supervisor', 'superrorcode'), ('exe', 'exeerrorcode'))
                if j.get(key) not in (None, 0, '0')]
        if j.get('transexitcode') not in (None, '', '0', 0):
            errs.append(f'exit {j["transexitcode"]}')
        label = {'done': 'finished', 'failed': 'failed', 'interrupted': 'ended under it by the batch job',
                 'running': j['jobstatus']}[status]
        title = (f"job {j['pandaid']} (task {j['jeditaskid']}): {label}"
                 + (f" ({', '.join(errs)})" if errs and status != 'done' else '')
                 + f", {(e - s) / 60:.1f} min from {s / 60:.1f} min"
                 + (f", {cores} cores" if cores > 1 else ''))
        units.append({'unit_id': j['pandaid'], 'status': status, 'start_s': s, 'end_s': e,
                      'events': int(j.get('nevents') or 0), 'title': title, 'slot': None,
                      'cores': cores, 'jeditaskid': j['jeditaskid'], 'jobstatus': j['jobstatus'],
                      'errors': ', '.join(errs) if status != 'done' else '',
                      'site': j['computingsite'], 'start_min': round(s / 60, 1),
                      'wall_s': round(e - s, 1)})
        listing = _nersc_portal_log_urls(j['computingsite'], j['pandaid'], fetch=False) \
            if str(j['computingsite'] or '').startswith('NERSC') else None
        m = _PILOT_TASK_RE.search(' '.join(str(v) for v in (listing or {}).values()))
        if m:
            tasks[j['pandaid']] = int(m.group(1))
    units.sort(key=lambda u: u['start_s'])
    lanes = {}
    lanes_from_record = bool(units) and all(u['unit_id'] in tasks for u in units)
    if lanes_from_record:
        for u in units:
            lanes.setdefault(tasks[u['unit_id']], []).append(u)
    else:
        free_at = []
        for u in units:
            lane = next((i for i, t in enumerate(free_at) if t <= u['start_s'] + 0.5), None)
            if lane is None:
                lane = len(free_at)
                free_at.append(0.0)
            free_at[lane] = u['end_s']
            lanes.setdefault(lane, []).append(u)
    ncore = int((worker or {}).get('ncore') or 0)
    max_cores = max((u['cores'] for u in units), default=1)
    # The pilots the allocation could have held: its cores over the jobs'
    # core count. Lanes nobody used stay on the plot, bare.
    if ncore:
        for i in range(ncore // max_cores):
            lanes.setdefault(i, [])
    rows = []
    for i in sorted(lanes):
        us = lanes[i]
        rows.append({'index': i, 'units': us,
                     # A job count beside the lane, except on a narrowed plot
                     # where it would label one lane in eight.
                     'right_text': (f'{len(us)} job{"s" if len(us) != 1 else ""}'
                                    if us and len(lanes) <= 40 else ''),
                     'busy_s': round(sum(u['end_s'] - u['start_s'] for u in us), 1)})
    cores_allocated = ncore or len(rows) * max_cores
    allocated = wall * cores_allocated
    busy = sum(core_s.values())
    # The idle after a pilot's last job: the cores waiting out the slowest
    # job of the wave, or the allocation's end.
    last_ends = [max(u['end_s'] for u in r['units']) for r in rows if r['units']]
    first_start = min((u['start_s'] for u in units), default=None)
    return {
        'worker': worker, 'wall_s': round(wall, 1), 'slots': len(rows),
        'cores_allocated': cores_allocated or None,
        'rows': rows, 'closes': [], 'harness': None, 'cut_s': None, 'cut_real': False,
        # For the shared renderer: pilots, not cores, one job count per lane.
        'lane_label': 'pilot', 'closes_lane': False, 'compact_lanes': len(rows) > 40,
        'lanes_from_record': lanes_from_record,
        'bounds_from_jobs': bounds_from_jobs,
        'live': bool(worker and not worker.get('endtime')) or counts['running'] > 0,
        'jobs': len(jobs), 'never_started': never_started, 'counts': counts,
        'core_s': {k: round(v, 1) for k, v in core_s.items()},
        # The same in core-hours, the unit an allocation is charged in.
        'core_h': {k: round(v / 3600, 1) for k, v in core_s.items()},
        'busy_core_h': round(busy / 3600, 1), 'allocated_core_h': round(allocated / 3600, 1),
        'idle_core_h': round(max(0.0, allocated - busy) / 3600, 1),
        'busy_s': round(busy, 1), 'allocated_s': round(allocated, 1),
        'idle_s': round(max(0.0, allocated - busy), 1),
        'busy_fraction': round(busy / allocated, 3) if allocated else None,
        'head_idle_s': round(first_start, 1) if first_start is not None else None,
        'last_job_end_s': round(max(last_ends), 1) if last_ends else None,
        'first_pilot_done_s': round(min(last_ends), 1) if last_ends else None,
        'units': units,
    }


def allocation_of_job(pandaid):
    """The (harvesterid, workerid) of the allocation a job ran in, from the
    job-worker links, which PanDA keeps after the worker record itself has
    aged out; None when the job has no link or the read fails."""
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(
                f'SELECT "harvesterid", "workerid" FROM "{PANDA_SCHEMA}"."harvester_rel_jobs_workers" '
                f'WHERE "pandaid" = %s ORDER BY "lastupdate" DESC LIMIT 1', [int(pandaid)])
            row = cursor.fetchone()
    except Exception as e:
        logger.error(f"allocation lookup failed for job {pandaid}: {e}")
        return None
    return (row[0], int(row[1])) if row else None


def es_from_shipped_record(pandaid, job_status=None, *, loss_confirmed=False):
    """The ``es`` block of a job that ended without its final report, from
    the record the harness shipped off the node as it went (swf-epicprod
    payload/es/es_record.py), as the sweep filed it under
    ``EpicProdJob.data['es_record']``. A confirmed worker loss makes the
    last observation the cut; otherwise it remains an incomplete snapshot.
    None when no record was filed."""
    from ..models import EpicProdJob
    job = EpicProdJob.objects.filter(pandaid=int(pandaid)).only('data').first()
    rec = ((job.data or {}).get('es_record') or {}).get('record') if job else None
    return es_record_report(rec, job_status, loss_confirmed=loss_confirmed)


def es_record_report(rec, job_status, *, loss_confirmed=False):
    """A missing final record alone does not establish worker loss."""
    if not isinstance(rec, dict) or not rec.get('written_at'):
        return None
    cut = float(rec['written_at'])
    terminal = job_status in ('finished', 'failed', 'closed', 'cancelled')
    lost = terminal and not rec.get('ended_at') and loss_confirmed
    incomplete = terminal and not rec.get('ended_at') and not lost
    interrupted = [dict(u, status='interrupted', ended_at=cut,
                        wall_s=round(cut - float(u.get('started_at') or cut), 1))
                   for u in rec.get('in_flight') or []]
    unshipped = [dict(u, status='unshipped') for u in rec.get('awaiting_close') or []]
    # The record's closes carry no units (es_harness_report takes a close's
    # units as a list); each done unit names its close.
    per_close = {}
    for u in rec.get('done') or []:
        if u.get('close') is not None:
            per_close.setdefault(int(u['close']), []).append(u.get('unit_id'))
    closes = [dict(c, units=per_close.get(int(c.get('index') or 0), []))
              for c in rec.get('closes') or []] + [
        {'index': c.get('index'), 'ok': False, 'running': not lost,
         'outcome': ('cut off' if lost else 'unfinished at last snapshot' if incomplete
                     else (c.get('progress') or {}).get('stage') or 'running'),
         'units': list(c.get('units') or []), 'progress': c.get('progress'),
         'wall_s': None if lost else round(max(0, cut - float(c.get('started_at') or cut)), 1),
         'started_at': c.get('started_at'), 'ended_at': cut} for c in rec.get('closing') or []]
    return {
        'kind': 'event_service', 'stamp': rec.get('stamp'), 'slots': rec.get('slots'),
        'started_at': rec.get('started_at'), 'ended_at': rec.get('ended_at'),
        'observed_at': cut, 'live': not terminal and not rec.get('ended_at'),
        'incomplete': incomplete,
        'payload_version': rec.get('payload_version', ''),
        'ranges_done': rec.get('done') or [], 'ranges_failed': rec.get('failed') or [],
        'ranges_interrupted': interrupted if lost else [],
        'ranges_unshipped': unshipped if lost else [], 'closes': closes,
        'ranges_running': [dict(u, status='running') for u in interrupted] if not lost else [],
        'ranges_awaiting_close': [dict(u, status='awaiting') for u in unshipped] if not lost else [],
        'preempted': {
            'real': True, 'at': cut,
            'after_s': round(cut - float(rec.get('started_at') or cut), 1),
            'interrupted_units': len(interrupted),
            'interrupted_events': sum(int(u.get('events') or 0) for u in interrupted),
            'unshipped_units': len(unshipped),
            'unshipped_events': sum(int(u.get('events') or 0) for u in unshipped)} if lost else None,
    }


def es_harness_report(conn, pandaid, job=None):
    """The node harness's account of an Event Service job, from the job
    report the pilot shipped as metadata (evgen_job_dispatcher.py es
    mode: the summary under ``es``, every unit's record with its events,
    wall, outputs and, for a failed unit, the payload's failed stage and
    error lines; swf-epicprod NODE_EVENT_DISPATCHER.md, The record).
    A job with no such report, a preempted job above all, whose node
    took the final report with it, is drawn from the record the harness
    shipped off the node as it went, as the sweep filed it
    (``es_from_shipped_record``). None when there is neither; never
    raises."""
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                f'SELECT "metadata" FROM "{PANDA_SCHEMA}"."metatable" WHERE "pandaid" = %s',
                [int(pandaid)])
            row = cursor.fetchone()
    except Exception as e:
        logger.error(f"harness report query failed for job {pandaid}: {e}")
        return None
    metadata = {}
    if row and row[0]:
        try:
            metadata = json.loads(row[0]) if isinstance(row[0], str) else row[0]
        except (ValueError, TypeError) as e:
            logger.error(f"job metadata unparsable for job {pandaid}: {e}")
            return None
    es = metadata.get('es') if isinstance(metadata, dict) else None
    if isinstance(es, dict) and es.get('shipped_closes'):
        # The report carries only units no close shipped; the filed record,
        # joined whole (swf-epicprod es_records.load), has them all.
        whole = es_from_shipped_record(pandaid, (job or {}).get('jobstatus'),
                                      loss_confirmed=(job or {}).get('piloterrorcode') == 1256)
        if whole is not None:
            es = dict(whole, closes=es.get('closes') or whole.get('closes'))
    if not isinstance(es, dict):
        es = es_from_shipped_record(pandaid, (job or {}).get('jobstatus'),
                                   loss_confirmed=(job or {}).get('piloterrorcode') == 1256)
        if es is None:
            return None
        metadata = {'payload_version': es.get('payload_version', '')}
    from swf_epicprod.es_closeout import unit_ranges
    units = []
    for status, key in (('done', 'ranges_done'), ('failed', 'ranges_failed'),
                        ('interrupted', 'ranges_interrupted'), ('unshipped', 'ranges_unshipped'),
                        ('running', 'ranges_running'), ('awaiting', 'ranges_awaiting_close')):
        for u in es.get(key) or []:
            if not isinstance(u, dict):
                continue
            rng = u.get('range') or {}
            units.append({
                'unit_id': u.get('unit_id'),
                'status': status,
                'ranges': [f'{first}-{last}' for first, last, _ in unit_ranges(u)],
                'first_event': rng.get('startEvent'),
                'last_event': rng.get('lastEvent'),
                'events': u.get('events'),
                'wall_s': u.get('wall_s'),
                'reconstructed': u.get('events_reconstructed'),
                'dids': [d.split('/')[-1] for d in (u.get('dids') or [])],
                'message': u.get('message') or '',
                'rc': u.get('rc'),
            })
    units.sort(key=lambda u: (u['first_event'] is None, u['first_event'] or 0))
    raw_es = es
    closes = []
    for c in es.get('closes') or []:
        if isinstance(c, dict):
            closes.append({'index': c.get('index'), 'outcome': c.get('outcome'),
                           'running': bool(c.get('running')),
                           'events': c.get('events'), 'units': len(c.get('units') or []),
                           'wall_s': c.get('wall_s'), 'did': (c.get('did') or '').split('/')[-1],
                           'message': c.get('message') or '', 'ok': bool(c.get('ok'))})
    return {
        'payload_version': metadata.get('payload_version') or '',
        'stamp': es.get('stamp'),
        'dataset': es.get('dataset'),
        'image': es.get('image'),
        'slots': es.get('slots'),
        'wall_s': es.get('wall_s'),
        'harness_rc': es.get('harness_rc'),
        'untaken_at_deadline': bool(es.get('untaken_at_deadline')),
        'preempted': es.get('preempted'),
        'units': units,
        'closes': closes,
        'raw': raw_es,
        'n_done': sum(1 for u in units if u['status'] == 'done'),
        'n_failed': sum(1 for u in units if u['status'] == 'failed'),
        'events_reconstructed': sum(int(u['reconstructed'] or 0) for u in units),
    }


def event_service_for_job(job, task_info):
    """The Event Service facts of one job for the job page and the study
    tool: flavor, events per range, the job's ranges, the verdict. None
    for a job that is not an Event Service job."""
    flavor = job.get('eventservice')
    try:
        flavor = int(flavor) if flavor is not None else 0
    except (TypeError, ValueError):
        flavor = 0
    if not flavor and 'eventservice' not in str(job.get('specialhandling') or ''):
        return None
    ranges = event_service_ranges(job.get('jeditaskid'), job.get('pandaid'),
                                  job.get('jobsetid'))
    out = {
        'flavor': flavor,
        'flavor_name': ES_JOB_FLAVORS.get(flavor, f'flag {flavor}'),
        'events_per_range': es_events_per_range((task_info or {}).get('splitrule')),
        'ranges': ranges,
        'verdict': es_verdict(job),
        'report': es_harness_report(connections['panda'], job.get('pandaid'), job=job),
    }
    if out['report']:
        out['report']['timeline'] = es_slot_timeline(job, out['report']['raw'])
        from ..es_plot import slot_plot_svg
        out['report']['svg'] = slot_plot_svg(out['report']['timeline'])
    return out


# ── DataTables query functions ───────────────────────────────────────────────

# Orderable columns for jobs and tasks (maps column name to SQL expression)
JOB_ORDER_COLUMNS = {f: f'"{f}"' for f in LIST_FIELDS}
TASK_ORDER_COLUMNS = {f: f'"{f}"' for f in TASK_LIST_FIELDS}

# Searchable columns for DataTables global search
JOB_SEARCH_FIELDS = ['pandaid', 'jeditaskid', 'produsername', 'jobstatus',
                     'computingsite', 'destinationsite', 'transformation']
INCOMPLETE_REGISTRATION_OUTCOMES = ('pending', 'unfinished')
TASK_SEARCH_FIELDS = ['jeditaskid', 'taskname', 'status', 'username',
                      'processingtype', 'workinggroup', 'transpath']


def task_history_days(taskid):
    """A window covering a task's entire lifetime, including its first day."""
    with connections['panda'].cursor() as cursor:
        cursor.execute(
            f'SELECT "creationdate" FROM "{PANDA_SCHEMA}"."jedi_tasks" '
            'WHERE "jeditaskid" = %s', [int(taskid)])
        row = cursor.fetchone()
    if not row or not row[0]:
        raise ValueError(f'Task {taskid} has no creation time')
    created = row[0]
    if timezone.is_naive(created):
        created = timezone.make_aware(created, timezone=dt_timezone.utc)
    return max(1, (timezone.now() - created).days + 1)


def _job_window_filter(days, ended_after=None, ended_before=None):
    """Exact completion interval when supplied; rolling activity otherwise."""
    if ended_after is not None and ended_before is not None:
        return (['"endtime" > %s', '"endtime" <= %s'],
                [ended_after, ended_before])
    cutoff = timezone.now() - timedelta(days=days)
    return ['"modificationtime" >= %s'], [cutoff]


def _status_clause(status):
    """A status filter's clause. ``queued`` is the census's not-started
    set (panda.census.NOT_STARTED), what the comp snapshot counts as a
    queue's queued jobs; any other value is one job status."""
    if status == 'queued':
        from .census import NOT_STARTED
        return ('"jobstatus" IN (' + ', '.join(['%s'] * len(NOT_STARTED)) + ')',
                list(NOT_STARTED))
    return '"jobstatus" = %s', [status]


def _registration_clause(registration):
    """The payload registration subset used by the dashboard and job list."""
    if registration != 'incomplete':
        return '', []
    return ('"processingtype" = %s AND "jobstatus" = %s AND '
            '("jobmetrics" ~ %s OR "jobmetrics" ~ %s)',
            ['epicproduction', 'finished'] + [
                metric_keys.regex('registration', outcome)
                for outcome in INCOMPLETE_REGISTRATION_OUTCOMES])


def _job_list_where(days, status=None, username=None, site=None,
                    taskid=None, reqid=None,
                    ended_after=None, ended_before=None, execsite=None,
                    registration=None):
    """The WHERE clauses and parameters a jobs-list request selects.

    Closed jobs (never run, disposed of by JEDI; see get_activity) are
    left out unless the request asks for them by status: they are a
    question about the task record, not a listing anyone reads
    through. ``execsite`` is the execute site the pilot reported
    (``destinationsite``: an OSG glidein's site)."""
    where, params = _job_window_filter(
        days, ended_after=ended_after, ended_before=ended_before)
    clause, values = _registration_clause(registration)
    if clause:
        where.append(clause)
        params.extend(values)

    if status:
        clause, vals = _status_clause(status)
        where.append(clause)
        params.extend(vals)
    else:
        where.append('"jobstatus" <> \'closed\'')
    if execsite:
        where.append('"destinationsite" = %s')
        params.append(execsite)
    if username:
        clause, vals = _effective_username_filter('produsername', username)
        where.append(clause)
        params.extend(vals)
    if site:
        clause, vals = site_clause(site)
        where.append(clause)
        params.extend(vals)
    if taskid:
        where.append('"jeditaskid" = %s')
        params.append(int(taskid))
    if reqid:
        where.append('"reqid" = %s')
        params.append(int(reqid))
    return where, params


def job_request_size(days=7, status=None, username=None, site=None,
                     taskid=None, reqid=None,
                     ended_after=None, ended_before=None, execsite=None,
                     registration=None):
    """How many jobs a jobs-list request covers, before anything is built
    for it: the number the page judges the request by. None when the
    count fails (logged), so the caller can proceed as asked."""
    where, params = _job_list_where(
        days, status=status, username=username, site=site,
        taskid=taskid, reqid=reqid,
        ended_after=ended_after, ended_before=ended_before,
        execsite=execsite, registration=registration)
    count_sql, count_params = build_union_count(where, params)
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(count_sql, count_params)
            return int(cursor.fetchone()[0])
    except Exception as e:                                   # noqa: BLE001
        logger.error(f"job_request_size count failed: {e}")
        return None


def list_jobs_dt(days=7, status=None, username=None, site=None,
                 taskid=None, reqid=None,
                 order_by='"pandaid" DESC', limit=100, offset=0, search=None,
                 ended_after=None, ended_before=None, execsite=None,
                 registration=None):
    """List PanDA jobs for DataTables (returns rows, total, filtered counts)."""
    where, params = _job_list_where(
        days, status=status, username=username, site=site,
        taskid=taskid, reqid=reqid,
        ended_after=ended_after, ended_before=ended_before, execsite=execsite,
        registration=registration)

    conn = connections['panda']

    # Total count (no search filter)
    count_sql, count_params = build_union_count(where, params)
    try:
        with conn.cursor() as cursor:
            cursor.execute(count_sql, count_params)
            total = cursor.fetchone()[0]
    except Exception as e:
        logger.error(f"list_jobs_dt count failed: {e}")
        return [], 0, 0

    # Apply search filter
    filtered_where = list(where)
    filtered_params = list(params)
    if search:
        search_clause, search_params = build_search_clauses(JOB_SEARCH_FIELDS, search)
        filtered_where.append(search_clause)
        filtered_params.extend(search_params)

    # Filtered count
    if search:
        fcount_sql, fcount_params = build_union_count(filtered_where, filtered_params)
        try:
            with conn.cursor() as cursor:
                cursor.execute(fcount_sql, fcount_params)
                filtered = cursor.fetchone()[0]
        except Exception as e:
            logger.error(f"list_jobs_dt filtered count failed: {e}")
            return [], total, 0
    else:
        filtered = total

    # Data query
    sql, full_params = build_union_query_dt(
        LIST_FIELDS, filtered_where, filtered_params,
        order_by=order_by, limit=limit, offset=offset,
    )

    rows = []
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, full_params)
            for row in cursor.fetchall():
                rows.append(row_to_dict(row, LIST_FIELDS))
    except Exception as e:
        logger.error(f"list_jobs_dt query failed: {e}")
        return [], total, filtered

    _apply_effective_owners(rows, 'produsername')
    return rows, total, filtered


def build_tasks_window(days=7, cap=5000, status=None):
    """Build the full tasks window for the cached tasks-list product.

    Every task in the days window (newest first, capped) with the batch
    job/file aggregates and computed fields. One aggregation pass serves
    every sort, filter, and page of the tasks list from the cached
    product; the retired per-draw LATERAL aggregation this replaces cost
    ~2 s per aggregate-sorted draw (measured 2026-07-25, 476-task window
    over 465k job records; this batch pass costs under a second, once
    per TTL).

    Raises on database failure so the cached-product builder surfaces
    the error instead of storing an empty window.
    """
    cutoff = timezone.now() - timedelta(days=days)
    where = ['COALESCE("modificationtime", "creationdate") >= %s']
    params = [cutoff]
    if status:
        where.append('"status" = %s')
        params.append(status)
    else:
        _stale = _stale_task_filter()
        where.append(_stale['clause'])
        params.extend(_stale['params'])

    field_list = ', '.join(f'"{f}"' for f in TASK_LIST_FIELDS)
    sql = f"""
        SELECT {field_list}
        FROM "{PANDA_SCHEMA}"."jedi_tasks"
        WHERE {' AND '.join(where)}
        ORDER BY "jeditaskid" DESC
        LIMIT {int(cap) + 1}
    """
    tasks = []
    with connections['panda'].cursor() as cursor:
        cursor.execute(sql, params)
        for row in cursor.fetchall():
            tasks.append(row_to_dict(row, TASK_LIST_FIELDS))

    truncated = len(tasks) > cap
    if truncated:
        logger.warning("build_tasks_window: window exceeds cap "
                       f"({len(tasks)} > {cap}); truncating — oldest "
                       "tasks in the window are not in the product")
        tasks = tasks[:cap]

    zero = {'nactive': 0, 'nfinished': 0, 'nfailed': 0, 'nrunning': 0,
            'nretries': 0, 'nfinalfailed': 0, 'nfilesfinished': 0,
            'nretries_finished': 0, 'nfinished_empty': 0}
    job_counts = _get_task_job_counts([t['jeditaskid'] for t in tasks])
    for t in tasks:
        c = job_counts.get(t['jeditaskid'], dict(zero))
        t.update(c)
        t['computed_failurerate'] = _compute_job_failurerate(c)
        t['computed_finalfailurerate'] = _compute_failurerate(c['nfinalfailed'], c['nfilesfinished'])
        t['computed_progress'] = _compute_progress(c['nactive'], c['nfinished'], c['nfailed'])
        t['avg_retries_success'] = _compute_avg_retries(
            c.get('nretries_finished'), c['nfinished'])
    _apply_effective_owners(tasks, 'username')
    _apply_processing_type_display(tasks)
    return {'tasks': tasks, 'count': len(tasks), 'truncated': truncated,
            'days': days}


def job_filter_counts(days=7, status=None, username=None, site=None,
                      taskid=None, reqid=None,
                      ended_after=None, ended_before=None, execsite=None,
                      registration=None):
    """Get filter option counts for job list (status, user, site, task)."""
    base_where, base_params = _job_window_filter(
        days, ended_after=ended_after, ended_before=ended_before)
    clause, values = _registration_clause(registration)
    if clause:
        base_where.append(clause)
        base_params.extend(values)

    if execsite:
        base_where.append('"destinationsite" = %s')
        base_params.append(execsite)
    if reqid:
        base_where.append('"reqid" = %s')
        base_params.append(int(reqid))

    conn = connections['panda']
    result = {}

    filter_config = [
        ('jobstatus', 'status', status),
        ('produsername', 'username', username),
        ('computingsite', 'site', site),
        ('jeditaskid', 'taskid', taskid),
    ]

    for db_field, filter_name, current_value in filter_config:
        # Apply all other filters except this one
        where = list(base_where)
        params = list(base_params)
        # The status facet keeps closed listed with its count, the way
        # an expert asks for closed jobs; the other facets count what the
        # listing shows, which leaves closed out unless it was asked for.
        if filter_name != 'status' and status != 'closed':
            where.append('"jobstatus" <> \'closed\'')
        for other_db_field, other_name, other_value in filter_config:
            if other_name != filter_name and other_value:
                if other_name == 'username':
                    clause, vals = _effective_username_filter(other_db_field, other_value)
                    where.append(clause)
                    params.extend(vals)
                    continue
                if other_name == 'status':
                    clause, vals = _status_clause(other_value)
                    where.append(clause)
                    params.extend(vals)
                    continue
                if other_name == 'taskid':
                    where.append('"jeditaskid" = %s')
                    params.append(int(other_value))
                    continue
                if other_name == 'site':
                    clause, vals = site_clause(other_value)
                    where.append(clause)
                    params.extend(vals)
                    continue
                clause, val = like_or_eq(other_db_field, other_value)
                where.append(clause)
                params.append(val)

        if filter_name == 'username':
            where_sql = ' WHERE ' + ' AND '.join(where) if where else ''
            sql = f"""
                SELECT "produsername", "jeditaskid", COUNT(*) FROM (
                    SELECT "produsername", "jeditaskid"
                    FROM "{PANDA_SCHEMA}"."jobsactive4"{where_sql}
                    UNION ALL
                    SELECT "produsername", "jeditaskid"
                    FROM "{PANDA_SCHEMA}"."jobsarchived4"{where_sql}
                ) combined
                GROUP BY "produsername", "jeditaskid"
            """
            full_params = list(params) + list(params)
        else:
            sql, full_params = build_union_count_by_field(db_field, where, params)
        try:
            with conn.cursor() as cursor:
                cursor.execute(sql, full_params)
                rows = cursor.fetchall()
                if filter_name == 'username':
                    result[filter_name] = _aggregate_effective_user_counts(rows)
                elif filter_name == 'taskid':
                    # As text, the form the page's filter state holds.
                    result[filter_name] = [(str(row[0]), row[1]) for row in rows]
                else:
                    result[filter_name] = [(row[0], row[1]) for row in rows]
        except Exception as e:
            logger.error(f"job_filter_counts {filter_name} failed: {e}")
            result[filter_name] = []

    return result


def task_filter_counts(days=7, status=None, username=None,
                       processingtype=None, workinggroup=None, queue=None):
    """Get filter option counts for task list."""
    cutoff = timezone.now() - timedelta(days=days)
    base_where = ['COALESCE("modificationtime", "creationdate") >= %s']
    base_params = [cutoff]

    if not status:
        _stale = _stale_task_filter()
        base_where.append(_stale['clause'])
        base_params.extend(_stale['params'])

    conn = connections['panda']
    result = {}

    filter_config = [
        ('status', 'status', status),
        ('username', 'username', username),
        ('processingtype', 'processingtype', processingtype),
        ('workinggroup', 'workinggroup', workinggroup),
        # The queue filter reads the task's pinned queue (the site field).
        ('site', 'queue', queue),
    ]

    for db_field, filter_name, current_value in filter_config:
        where = list(base_where)
        params = list(base_params)
        for other_db_field, other_name, other_value in filter_config:
            if other_name != filter_name and other_value:
                if other_name == 'username':
                    clause, vals = _effective_username_filter(other_db_field, other_value)
                    where.append(clause)
                    params.extend(vals)
                elif other_db_field in ('processingtype', 'site') \
                        and other_value == '__blank__':
                    where.append(f'("{other_db_field}" IS NULL '
                                 f'OR "{other_db_field}" = %s)')
                    params.append('')
                else:
                    where.append(f'"{other_db_field}" = %s')
                    params.append(other_value)

        if filter_name == 'username':
            where_sql = ' WHERE ' + ' AND '.join(where) if where else ''
            sql = f"""
                SELECT "username", "jeditaskid", COUNT(*)
                FROM "{PANDA_SCHEMA}"."jedi_tasks"{where_sql}
                GROUP BY "username", "jeditaskid"
            """
            full_params = list(params)
        else:
            sql, full_params = build_task_count_by_field(db_field, where, params)
        try:
            with conn.cursor() as cursor:
                cursor.execute(sql, full_params)
                rows = cursor.fetchall()
                if filter_name == 'username':
                    result[filter_name] = _aggregate_effective_user_counts(rows)
                elif filter_name == 'processingtype':
                    result[filter_name] = [
                        (label, count, filter_value)
                        for label, count, filter_value
                        in _aggregate_processing_type_counts(rows)
                    ]
                else:
                    result[filter_name] = [(row[0], row[1]) for row in rows]
        except Exception as e:
            logger.error(f"task_filter_counts {filter_name} failed: {e}")
            result[filter_name] = []

    return result


def get_task(jeditaskid):
    """Get a single JEDI task record."""
    conn = connections['panda']
    field_list = ', '.join(f'"{f}"' for f in TASK_LIST_FIELDS)
    sql = f"""
        SELECT {field_list}
        FROM "{PANDA_SCHEMA}"."jedi_tasks"
        WHERE "jeditaskid" = %s
    """
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, [jeditaskid])
            row = cursor.fetchone()
    except Exception as e:
        logger.error(f"get_task query failed: {e}")
        return {"error": str(e)}

    if not row:
        return {"error": f"Task {jeditaskid} not found"}

    task = row_to_dict(row, TASK_LIST_FIELDS)
    zero = {'nactive': 0, 'nfinished': 0, 'nfailed': 0, 'nrunning': 0,
            'nretries': 0, 'nfinalfailed': 0, 'nfilesfinished': 0,
            'nretries_finished': 0, 'nfinished_empty': 0}
    c = _get_task_job_counts([jeditaskid]).get(jeditaskid, dict(zero))
    task.update(c)
    task['computed_failurerate'] = _compute_job_failurerate(c)
    task['computed_finalfailurerate'] = _compute_failurerate(c['nfinalfailed'], c['nfilesfinished'])
    task['avg_retries_success'] = _compute_avg_retries(
        c.get('nretries_finished'), c['nfinished'])
    task['computed_progress'] = _compute_progress(c['nactive'], c['nfinished'], c['nfailed'])
    _apply_effective_owners([task], 'username')
    task['datasets'] = _get_task_datasets(jeditaskid)
    task['taskparams'], task['job_parameters'] = _get_task_parameters(jeditaskid)
    task['task_record'] = _get_task_record(jeditaskid)
    return task


def get_task_operation_targets(jedi_task_ids):
    """Return current identity/status fields for a bounded task-id list."""
    ids = [int(task_id) for task_id in jedi_task_ids]
    if not ids:
        return []
    placeholders = ', '.join(['%s'] * len(ids))
    sql = f"""
        SELECT "jeditaskid", "taskname", "status", "site"
        FROM "{PANDA_SCHEMA}"."jedi_tasks"
        WHERE "jeditaskid" IN ({placeholders})
    """
    connection = connections['panda']
    with connection.cursor() as cursor:
        cursor.execute(sql, ids)
        rows = cursor.fetchall()
    by_id = {
        int(row[0]): {
            'jeditaskid': int(row[0]),
            'taskname': row[1] or '',
            'status': row[2] or '',
            'site': row[3] or '',
        }
        for row in rows
    }
    return [by_id[task_id] for task_id in ids if task_id in by_id]


def canary_probe_activity(days=30, limit_jobs=100):
    """Canary probe tasks and jobs — everything carrying processing
    type 'canary' in the window, for the canary probes page. Tasks
    gain per-status job counts; jobs come newest first, bounded."""
    cutoff = timezone.now() - timedelta(days=days)
    conn = connections['panda']
    tasks = []
    jobs = []
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                f'SELECT "jeditaskid", "taskname", "status", "site", '
                f'"creationdate", "modificationtime" '
                f'FROM "{PANDA_SCHEMA}"."jedi_tasks" '
                f"WHERE \"processingtype\" = 'canary' "
                f'AND COALESCE("modificationtime", "creationdate") >= %s '
                f'ORDER BY "jeditaskid" DESC', [cutoff])
            for row in cursor.fetchall():
                tasks.append(dict(zip(
                    ('jeditaskid', 'taskname', 'status', 'queue',
                     'creationdate', 'modificationtime'), row)))
            for table in ('jobsactive4', 'jobsarchived4'):
                cursor.execute(
                    f'SELECT "pandaid", "jeditaskid", "jobstatus", '
                    f'"computingsite", "starttime", "endtime", '
                    f'"transexitcode", "piloterrordiag" '
                    f'FROM "{PANDA_SCHEMA}"."{table}" '
                    f"WHERE \"processingtype\" = 'canary' "
                    f'AND "modificationtime" >= %s', [cutoff])
                for row in cursor.fetchall():
                    jobs.append(dict(zip(
                        ('pandaid', 'jeditaskid', 'jobstatus',
                         'computingsite', 'starttime', 'endtime',
                         'transexitcode', 'piloterrordiag'), row)))
    except Exception as e:
        logger.error(f"canary_probe_activity query failed: {e}")
        return {'error': str(e)}
    counts = {}
    for job in jobs:
        entry = counts.setdefault(job['jeditaskid'], {})
        entry[job['jobstatus']] = entry.get(job['jobstatus'], 0) + 1
    for task in tasks:
        task['job_counts'] = counts.get(task['jeditaskid'], {})
    jobs.sort(key=lambda j: -(j['pandaid'] or 0))
    return {'tasks': tasks, 'jobs': jobs[:limit_jobs]}


def queue_observed(panda_queue, days=30):
    """What a queue actually is, from the jobs that ran on it.

    The declared schedconfig says what a queue offers; this says what it
    delivered. Per processor: how many distinct nodes carried it, how many
    jobs ran and how they ended, the middle of their CPU efficiency, and
    the memory they actually took. A queue is judged against its own
    history this way rather than against another site's declaration
    (the node map and benchmark record, swf inflight
    swf-node-map-benchmarks).

    Cost is a month of jobs, so callers cache it.
    """
    conn = connections['panda']
    since = timezone.now() - timedelta(days=days)
    host_expr = 'regexp_replace(COALESCE("modificationhost", \'\'), \'^.*@\', \'\')'
    sql = f"""
        SELECT COALESCE("cpuconsumptionunit", 'unknown') AS processor,
               COUNT(DISTINCT {host_expr}) AS nodes,
               COUNT(*) AS jobs,
               COUNT(*) FILTER (WHERE "jobstatus" = 'finished') AS finished,
               COUNT(*) FILTER (WHERE "jobstatus" = 'failed') AS failed,
               -- Over finished jobs only. A job that died in its first
               -- minute consumed no CPU, so including failures measures the
               -- failure rate and calls it a slow processor: at
               -- BNL_OSG_EPIC_PROD_1 that read an EPYC 7452 as 0.003.
               PERCENTILE_DISC(0.5) WITHIN GROUP (
                   ORDER BY CASE WHEN "wall_time" > 0 AND "jobstatus" = 'finished'
                            THEN "cpu_seconds" / "wall_time" END) AS efficiency,
               PERCENTILE_DISC(0.5) WITHIN GROUP (
                   ORDER BY CASE WHEN "jobstatus" = 'finished'
                            THEN "maxrss" END) AS rss_median,
               PERCENTILE_DISC(0.9) WITHIN GROUP (
                   ORDER BY CASE WHEN "jobstatus" = 'finished'
                            THEN "maxrss" END) AS rss_p90,
               MAX("corecount") AS cores
        FROM (
            SELECT "computingsite", "modificationhost", "jobstatus",
                   "cpuconsumptionunit", "maxrss", "corecount",
                   "cpuconsumptiontime" AS cpu_seconds,
                   EXTRACT(EPOCH FROM ("endtime" - "starttime"))
                       * GREATEST(COALESCE("actualcorecount", "corecount", 1), 1)
                       AS wall_time
            FROM "{PANDA_SCHEMA}"."jobsarchived4"
            WHERE "computingsite" = %s AND "modificationtime" >= %s
              AND "starttime" IS NOT NULL AND "endtime" IS NOT NULL
        ) j
        GROUP BY processor
        ORDER BY jobs DESC
    """
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql, [panda_queue, since])
            rows = cursor.fetchall()
    except Exception as e:                                   # noqa: BLE001
        logger.error('queue_observed failed for %s: %s', panda_queue, e)
        return {'error': str(e), 'processors': [], 'days': days}

    processors = []
    for (processor, nodes, jobs, finished, failed, efficiency,
         rss_median, rss_p90, cores) in rows:
        processors.append({
            'processor': processor,
            'nodes': nodes,
            'jobs': jobs,
            'finished': finished,
            'failed': failed,
            'failure_rate': round(failed / jobs, 3) if jobs else None,
            'efficiency': round(float(efficiency), 3) if efficiency else None,
            # In megabytes: the record keeps kilobytes and a seven-digit
            # number of them reads as noise.
            'rss_median_mb': round(int(rss_median) / 1024) if rss_median else None,
            'rss_p90_mb': round(int(rss_p90) / 1024) if rss_p90 else None,
            'cores': cores,
        })
    # An outlier is a processor the queue itself contradicts: it carried
    # real work and delivered at a different rate from the queue's own
    # middle. Named, never excluded here — exclusion is a human decision.
    efficiencies = [p['efficiency'] for p in processors if p['efficiency']]
    middle = _quantile(efficiencies, 0.5)
    total_jobs = sum(p['jobs'] for p in processors)
    total_failed = sum(p['failed'] for p in processors)
    queue_failure = (total_failed / total_jobs) if total_jobs else 0
    for entry in processors:
        # Two different kinds of outlier, and conflating them hides the
        # worse one: a processor can deliver at the queue's rate and still
        # deliver almost nothing. At BNL_OSG_EPIC_PROD_1 a Xeon 6230R runs
        # at 0.988 efficiency with 95% of its jobs failing.
        entry['slow'] = bool(
            middle and entry['efficiency'] and entry['jobs'] >= 20
            and entry['efficiency'] < middle * 0.8)
        # Above the queue's own rate by a margin, not by a multiple: on a
        # queue already failing 73% of its jobs, 1.5 times that is over 1.0
        # and nothing can ever clear it, which left the column empty on the
        # very queue that needed it.
        entry['failing'] = bool(
            entry['jobs'] >= 20 and entry['failure_rate']
            and entry['failure_rate'] >= max(queue_failure + 0.15, 0.3))
        entry['outlier'] = entry['slow'] or entry['failing']
    return {'processors': processors, 'days': days, 'median_efficiency': middle,
            'failure_rate': round(queue_failure, 3),
            'nodes': sum(p['nodes'] for p in processors),
            'jobs': sum(p['jobs'] for p in processors)}
