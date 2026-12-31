"""The segfault catalog: crash signatures from the crash inventory.

swf-epicprod docs/SEGFAULT_DIAGNOSIS.md. The inventory
(scripts/segfault-inventory.py) writes one EpicProdJob row per payload
crash; this module groups them into CrashSignature rows at record level
(exit code x PanDA task), reads the class from the record, and serves
the catalog to the page, the MCP tools and the REST endpoints from
swfdb alone. Nothing here reaches the PanDA database except
``task_totals``, which the nightly builder calls; no page render path
does.

Class reading, thresholds in SysConfig (``segfault_class_*``):

- ``abort``: exit 134, whatever the rate;
- ``configuration_dead``: crash rate at or above ``dead_rate``;
- ``storm``: rate at or above ``storm_rate`` and the interquartile
  range of time to death under ``storm_iqr`` of the median;
- ``sparse``: rate under ``sparse_rate``;
- ``mixed`` otherwise, a class to look at rather than a verdict.

Jobs killed for their memory are the ``memory`` class (SEGFAULT_DIAGNOSIS.md,
Memory kills): one signature per task and stage, built by
``build_memory_signatures`` from aggregate queries on the PanDA record
with no row per job, and a few representative jobs written by the
inventory as EpicProdJob rows of phase ``payload_memory``.
"""
import json
import logging
import re
from swf_epicprod.payload import metric_keys
from collections import defaultdict
from datetime import datetime, timezone as dt_timezone

from django.db import connections
from django.utils import timezone

from . import payload_logs
from .epicprod_inventory import TRACE_MAX_FRAMES
from .models import CrashSignature, EpicProdJob, SysConfig

logger = logging.getLogger(__name__)

PHASE = 'payload_crash'
MEMORY_PHASE = 'payload_memory'
MEMORY_CLASS = 'memory'
INPUT_PHASE = 'payload_input'
INPUT_CLASS = 'input'
# A job whose stage logs ran over the Hilog threshold, finished or failed
# (SEGFAULT_DIAGNOSIS.md, Hilog).
HILOG_PHASE = 'payload_hilog'
HILOG_CLASS = 'hilog'
# An Event Service unit that crashed inside a finished job
# (SEGFAULT_DIAGNOSIS.md, Event Service units).
ES_CLASS = 'es_unit'
SIGNAL_NAMES = {6: 'SIGABRT', 7: 'SIGBUS', 8: 'SIGFPE', 11: 'SIGSEGV'}
CLASS_LABELS = {
    'storm': 'Storm', 'configuration_dead': 'Config dead',
    'sparse': 'Sparse', 'abort': 'Abort', 'mixed': 'Mixed',
    MEMORY_CLASS: 'Memory', INPUT_CLASS: 'Bad input', ES_CLASS: 'ES unit',
    HILOG_CLASS: 'Hilog',
}
STAGE_LABELS = {'simulation': 'simu', 'reconstruction': 'reco'}
# What a signature records, the Kind facet of the catalog and the runs
# page: a segfault (the payload died on a signal it raised itself:
# SIGSEGV, SIGABRT, SIGBUS, SIGFPE), a himem job (killed from outside
# for its memory), bad input (a stage that stopped on an error it
# reported, exit 1; SEGFAULT_DIAGNOSIS.md, Bad input) or hilog (a job whose
# stage logs ran over the threshold, whether or not it failed;
# SEGFAULT_DIAGNOSIS.md, Hilog).
KIND_SEGFAULT, KIND_HIMEM, KIND_INPUT, KIND_HILOG = 'segfault', 'himem', 'badinput', 'hilog'
KIND_LABELS = {KIND_SEGFAULT: 'Segfault', KIND_HIMEM: 'Himem', KIND_INPUT: 'Bad input',
               KIND_HILOG: 'Hilog'}
KIND_ORDER = [KIND_SEGFAULT, KIND_HIMEM, KIND_INPUT, KIND_HILOG]
# The stages whose reported stop is a bad-input failure.
INPUT_STAGES = ('simulation', 'reconstruction')
# How a memory kill removed the job, read from the pilot error, with the
# conventional status of the signal it received (128 plus the signal).
MEMORY_MECHANISMS = {
    'cgroup': {'label': 'memory cgroup kill', 'exit_code': 137, 'signal': 9},
    'eviction': {'label': 'batch eviction (SIGTERM)', 'exit_code': 143, 'signal': 15},
    'sigkill': {'label': 'SIGKILL above the request', 'exit_code': 137, 'signal': 9},
}


def is_memory(sig):
    return getattr(sig, 'class_hint', '') == MEMORY_CLASS


def is_input(sig):
    return getattr(sig, 'class_hint', '') == INPUT_CLASS


def is_hilog(sig):
    return getattr(sig, 'class_hint', '') == HILOG_CLASS


def sig_phase(sig):
    """The EpicProdJob phase of a signature's jobs."""
    return (MEMORY_PHASE if is_memory(sig) else INPUT_PHASE if is_input(sig)
            else HILOG_PHASE if is_hilog(sig) else PHASE)


def stage_label(stage):
    """The short stage a key carries: simu, reco, another stage's own
    name, or '' for a crash whose stage the record does not know."""
    stage = str(stage or '')
    return STAGE_LABELS.get(stage, stage)


def record_key(exit_code, jeditaskid, stage=''):
    """A record-level key: exit code by task, and by stage when the task's
    crashes split by stage (SEGFAULT_DIAGNOSIS.md, Signature record)."""
    key = f'exit{int(exit_code)}:task{int(jeditaskid)}'
    return f'{key}:{stage}' if stage else key


def memory_key(jeditaskid, stage=''):
    """A memory signature's key: the task, and the stage when the task's
    kills split by stage."""
    key = f'memory:task{int(jeditaskid)}'
    return f'{key}:{stage}' if stage else key


def input_key(jeditaskid, stage=''):
    """A bad-input signature's key: the task, and the stage when the
    task's failures split by stage."""
    key = f'input:task{int(jeditaskid)}'
    return f'{key}:{stage}' if stage else key


def hilog_key(jeditaskid):
    """A Hilog signature's key: the task. A job's log total is not by
    stage, so a task holds one."""
    return f'hilog:task{int(jeditaskid)}'


def job_filter(sig):
    """The Q that selects a signature's own crashed jobs: its tasks, its
    exit code, and its stage where the entry is a stage entry; for a
    trace-level entry, its members' filters joined."""
    from django.db.models import Q
    if sig.level == 'trace':
        members = CrashSignature.objects.filter(key__in=list((sig.data or {}).get('members') or []))
        q = Q(pk__in=[])
        for m in members:
            q |= job_filter(m)
        return q
    task_ids = [t.get('jeditaskid') for t in (sig.tasks or []) if t.get('jeditaskid')]
    if is_es_unit(sig):
        # An Event Service unit signature's jobs are the jobs whose filed
        # records carry its crashed units.
        return Q(pandaid__in=sorted({c.get('pandaid') for u in ((sig.data or {}).get('units') or [])
                                     for c in u.get('crashes') or [] if c.get('pandaid')}))
    if is_memory(sig) or is_input(sig) or is_hilog(sig):
        # A memory, bad-input or Hilog signature's jobs are its
        # representatives, whatever status the job ended in.
        q = Q(phase=sig_phase(sig), jeditaskid__in=task_ids)
    else:
        q = Q(phase=PHASE, jeditaskid__in=task_ids, data__crash__exit_code=sig.exit_code)
    stage = (sig.data or {}).get('stage')
    if (sig.data or {}).get('split'):
        if stage:
            q &= Q(data__crash__stage__in=[k for k, v in STAGE_LABELS.items() if v == stage] + [stage])
        else:
            q &= (Q(data__crash__stage='') | Q(data__crash__stage__isnull=True))
    return q
CLASS_ORDER = ['storm', 'configuration_dead', 'mixed', 'sparse', 'abort', ES_CLASS, MEMORY_CLASS,
               INPUT_CLASS, HILOG_CLASS]
STATUS_LABELS = dict(CrashSignature.STATUSES)

# Fields the record pass owns; everything else on a signature (status,
# verdict, trace, reproduction, assessments, package) belongs to the
# later stages and survives a rebuild.
RECORD_FIELDS = ['level', 'exit_code', 'signal', 'class_hint', 'tasks',
                 'configuration', 'sites', 'crashes', 'rate', 'minutes_p10',
                 'minutes_p50', 'first_seen', 'last_seen', 'rows_lost',
                 'events_lost', 'data', 'updated_at']

THRESHOLD_DEFAULTS = {
    'segfault_class_dead_rate': 0.95,
    'segfault_class_storm_rate': 0.20,
    'segfault_class_storm_iqr': 0.20,
    'segfault_class_sparse_rate': 0.05,
    # A SIGTERM eviction or a SIGKILL is a memory kill when the job's peak
    # resident memory reached this fraction of its request.
    'segfault_memory_rss_fraction': 0.9,
    # A job is chatty (the Hilog kind) when its stage logs reach this many
    # MB (the payload digest's pLogMB). Provisional, to be set from the
    # first readings (SEGFAULT_DIAGNOSIS.md, Hilog).
    'segfault_hilog_mb': 100,
}


def thresholds():
    """The class thresholds, each seeded into SysConfig at its default on
    first read, so every knob is on the System page."""
    out = {}
    for key, default in THRESHOLD_DEFAULTS.items():
        value = SysConfig.get_setting(key, default)
        try:
            out[key] = float(value)
        except (TypeError, ValueError):
            logger.error('SysConfig %s=%r is not a number; using %s',
                         key, value, default)
            out[key] = default
    return out


def _percentile(values, p):
    if not values:
        return None
    values = sorted(values)
    if len(values) == 1:
        return values[0]
    pos = (len(values) - 1) * p
    lo, hi = int(pos), min(int(pos) + 1, len(values) - 1)
    return round(values[lo] + (values[hi] - values[lo]) * (pos - lo), 1)


def classify(exit_code, rate, minutes, th):
    """The class reading from the record: exit code, crash rate and the
    spread of time to death."""
    if exit_code == 134:
        return 'abort'
    if rate is None:
        return 'mixed'
    if rate >= th['segfault_class_dead_rate']:
        return 'configuration_dead'
    p25, p50, p75 = (_percentile(minutes, 0.25), _percentile(minutes, 0.5),
                     _percentile(minutes, 0.75))
    if (rate >= th['segfault_class_storm_rate'] and p50
            and (p75 - p25) < th['segfault_class_storm_iqr'] * p50):
        return 'storm'
    if rate < th['segfault_class_sparse_rate']:
        return 'sparse'
    return 'mixed'


# ------------------------------------------------------------- the record

def task_totals(jeditaskids):
    """{jeditaskid: {'finished': n, 'failed': n}} over the tasks' whole
    life from the PanDA record; the builder's call, never a page's."""
    from .panda.constants import PANDA_SCHEMA
    ids = sorted({int(t) for t in jeditaskids if t})
    if not ids:
        return {}
    out = defaultdict(lambda: {'finished': 0, 'failed': 0})
    with connections['panda'].cursor() as cur:
        cur.execute(
            f"""SELECT "jeditaskid", "jobstatus", count(*)
                FROM "{PANDA_SCHEMA}"."jobsarchived4"
                WHERE "jeditaskid" = ANY(%s) AND "jobstatus" IN ('finished', 'failed')
                GROUP BY 1, 2""", [ids])
        for tid, status, n in cur.fetchall():
            out[int(tid)][status] = int(n)
    return dict(out)


def _configuration(prod_task, payload_version=''):
    """The configuration block of a task's signature."""
    if prod_task is None:
        return {}
    dataset = getattr(prod_task, 'dataset', None)
    config = getattr(prod_task, 'prod_config', None)
    campaign = getattr(prod_task, 'campaign', None) or getattr(dataset, 'campaign', None)
    physics = getattr(dataset, 'physics_tag', None)
    return {
        'prod_task': prod_task.name,
        'campaign': getattr(campaign, 'name', '') if campaign else '',
        'composed_name': getattr(dataset, 'composed_name', '') if dataset else '',
        'process': getattr(physics, 'name', '') if physics else '',
        'prod_config_id': getattr(config, 'id', None) if config else None,
        'prod_config': getattr(config, 'name', '') if config else '',
        'container_image': getattr(config, 'container_image', '') if config else '',
        'detector_version': getattr(dataset, 'detector_version', '') if dataset else '',
        'payload_version': payload_version or '',
    }


def _iso(dt):
    return dt.isoformat(timespec='seconds') if dt else None


def _parse_dt(text):
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=dt_timezone.utc)


def _row_key(row):
    file_col = row.get('file') or ''
    head, _, stem = file_col.rpartition('/')
    return head, stem, f"{int(row.get('ichunk') or 0):04d}"


def _rows_lost(prod_task, rows):
    """(rows_lost, events_lost, note) for the crashed rows of a
    configuration: those with no delivered RECO output in any attempt,
    read through the delivery lookup the residual rerun uses. A lookup
    that cannot be made is reported, never guessed."""
    if prod_task is None:
        return None, None, 'no PCS task'
    if not rows:
        return None, None, 'rows unresolved'
    try:
        from pcs.commands import _delivered_row_keys
        keys, dids, _arrival = _delivered_row_keys(prod_task)
    except Exception as e:                                    # noqa: BLE001
        logger.error('segfault rows_lost %s: delivery lookup failed: %s',
                     prod_task.name, e)
        return None, None, f'delivery lookup failed: {str(e)[:120]}'
    if keys is None:
        return None, None, 'no recorded RECO outputs'
    lost = [r for r in rows.values() if _row_key(r) not in keys]
    return (len(lost), sum(int(r.get('nevents') or 0) for r in lost),
            f'{len(dids)} RECO dataset(s) checked')


def build_record_signatures(jeditaskids=None, rows_lost=True,
                            rows_lost_max_tasks=50):
    """Group the crash inventory into record-level signatures and upsert
    them. ``jeditaskids`` limits the pass to those tasks (the nightly
    top-up); None rebuilds every task in the inventory. Returns a
    summary dict."""
    from pcs.models import PandaTasks
    th = thresholds()
    qs = EpicProdJob.objects.filter(phase=PHASE)
    if jeditaskids:
        qs = qs.filter(jeditaskid__in=[int(t) for t in jeditaskids])
    # A task whose crashes carry two or more known stages splits by
    # stage: one entry per stage, the stage on the key, and the crashes
    # with no stage under the plain key (SEGFAULT_DIAGNOSIS.md, Signature
    # record). Every other task keeps its plain key.
    stages_by_task = defaultdict(set)
    for job in qs.only('jeditaskid', 'data').iterator(chunk_size=5000):
        crash = (job.data or {}).get('crash') or {}
        label = stage_label(crash.get('stage'))
        if label:
            stages_by_task[(int(crash.get('exit_code') or 0),
                            int(job.jeditaskid) if job.jeditaskid else 0)].add(label)
    split_tasks = {k for k, v in stages_by_task.items() if len(v) >= 2}
    groups = {}
    for job in qs.only('pandaid', 'jeditaskid', 'prod_task_id', 'seq_number',
                       'data').iterator(chunk_size=5000):
        crash = (job.data or {}).get('crash') or {}
        exit_code = int(crash.get('exit_code') or 0)
        tid = int(job.jeditaskid) if job.jeditaskid else 0
        stage = stage_label(crash.get('stage')) if (exit_code, tid) in split_tasks else ''
        g = groups.get((exit_code, tid, stage))
        if g is None:
            g = groups[(exit_code, tid, stage)] = {
                'exit_code': exit_code, 'jeditaskid': tid, 'stage': stage,
                'split': (exit_code, tid) in split_tasks,
                'taskname': crash.get('taskname') or '',
                'prod_task_id': job.prod_task_id, 'crashes': 0,
                'minutes': [], 'sites': defaultdict(lambda: {'crashes': 0, 'hosts': set()}),
                'first': None, 'last': None, 'rows': {}, 'unresolved_rows': 0,
                'stages': defaultdict(int), 'payload_version': '',
            }
        g['crashes'] += 1
        if crash.get('minutes') is not None:
            g['minutes'].append(float(crash['minutes']))
        site = g['sites'][crash.get('computingsite') or 'unknown']
        site['crashes'] += 1
        if crash.get('modificationhost'):
            site['hosts'].add(crash['modificationhost'])
        seen = _parse_dt(crash.get('endtime') or crash.get('modificationtime'))
        if seen:
            g['first'] = seen if not g['first'] or seen < g['first'] else g['first']
            g['last'] = seen if not g['last'] or seen > g['last'] else g['last']
        if crash.get('row'):
            g['rows'][job.seq_number] = crash['row']
        else:
            g['unresolved_rows'] += 1
        if crash.get('stage'):
            g['stages'][crash['stage']] += 1
        digest = crash.get('digest') or {}
        if digest.get('version') and not g['payload_version']:
            g['payload_version'] = digest['version']
        if crash.get('container') and not g.get('container'):
            g['container'] = crash['container']

    totals = task_totals([g['jeditaskid'] for g in groups.values()])
    prod_tasks = {}
    payload_versions = {}
    for pt in PandaTasks.objects.filter(
            jedi_task_id__in=[g['jeditaskid'] for g in groups.values()]
    ).select_related('prod_task', 'prod_task__dataset', 'prod_task__prod_config',
                     'prod_task__dataset__physics_tag', 'prod_task__campaign',
                     'prod_task__dataset__campaign'):
        prod_tasks[pt.jedi_task_id] = pt.prod_task
        payload_versions[pt.jedi_task_id] = (pt.metadata or {}).get('payload_version', '')

    # Loss is a delivery lookup per configuration; the largest signatures
    # first, bounded per pass.
    lost_budget = rows_lost_max_tasks if rows_lost else 0
    summary = {'signatures': 0, 'created': 0, 'classes': defaultdict(int),
               'rows_lost_checked': 0}
    now = timezone.now()
    split_keys = defaultdict(list)
    for (exit_code, tid, stage) in groups:
        if (exit_code, tid) in split_tasks:
            split_keys[(exit_code, tid)].append(record_key(exit_code, tid, stage))
    for (exit_code, tid, stage), g in sorted(groups.items(),
                                             key=lambda kv: -kv[1]['crashes']):
        tot = totals.get(tid, {'finished': 0, 'failed': 0})
        denom = tot['finished'] + tot['failed']
        rate = g['crashes'] / denom if denom else None
        class_hint = classify(exit_code, rate, g['minutes'], th)
        prod_task = prod_tasks.get(tid)
        key = record_key(exit_code, tid, stage)
        sig = CrashSignature.objects.filter(key=key).first()
        created = sig is None
        if created:
            sig = CrashSignature(key=key, status='new')
            if g['split'] and stage:
                _inherit_from_plain(sig, exit_code, tid, stage)
        lost_note = (sig.data or {}).get('rows_lost_note') or 'not checked'
        lost, events_lost = sig.rows_lost, sig.events_lost
        if lost_budget > 0 and prod_task is not None and g['rows']:
            lost, events_lost, lost_note = _rows_lost(prod_task, g['rows'])
            lost_budget -= 1
            summary['rows_lost_checked'] += 1
        elif prod_task is None:
            lost, events_lost, lost_note = None, None, 'no PCS task'
        elif not g['rows']:
            lost, events_lost, lost_note = None, None, 'rows unresolved'
        sig.exit_code = exit_code
        sig.signal = exit_code - 128
        sig.class_hint = class_hint
        sig.tasks = [{
            'jeditaskid': tid, 'taskname': g['taskname'],
            'crashes': g['crashes'], 'finished': tot['finished'],
            'failed': tot['failed'], 'first_seen': _iso(g['first']),
            'last_seen': _iso(g['last']),
        }]
        sig.configuration = _configuration(prod_task, payload_versions.get(tid, '')
                                           or g['payload_version'])
        # The image the crashed task ran, from its PanDA task parameters:
        # what a reproduction runs, whatever the configuration says now.
        sig.configuration['container_image_ran'] = g.get('container', '')
        sig.sites = sorted(
            ({'site': s, 'crashes': v['crashes'], 'hosts': len(v['hosts'])}
             for s, v in g['sites'].items()),
            key=lambda s: -s['crashes'])
        sig.crashes = g['crashes']
        sig.rate = round(rate, 4) if rate is not None else None
        sig.minutes_p10 = _percentile(g['minutes'], 0.10)
        sig.minutes_p50 = _percentile(g['minutes'], 0.50)
        sig.first_seen, sig.last_seen = g['first'], g['last']
        sig.rows_lost, sig.events_lost = lost, events_lost
        data = dict(sig.data or {})
        data.update({
            'hosts': len({h for v in g['sites'].values() for h in v['hosts']}),
            'rows_resolved': len(g['rows']),
            'rows_unresolved': g['unresolved_rows'],
            'minutes_p25': _percentile(g['minutes'], 0.25),
            'minutes_p75': _percentile(g['minutes'], 0.75),
            'stages': dict(g['stages']),
            'rows_lost_note': lost_note,
            'record_built_at': _iso(now),
            'stage': stage,
            'split': g['split'],
            'split_keys': sorted(split_keys.get((exit_code, tid), [])),
        })
        sig.data = data
        sig.updated_at = now
        sig.save()
        summary['signatures'] += 1
        summary['created'] += int(created)
        summary['classes'][class_hint] += 1
    # A split task's plain entry that holds no crash any more (every job
    # carries a stage) is retired: its fields have moved to the stage
    # entries; the findings that named it name the stage entries.
    retired = 0
    for (exit_code, tid) in split_tasks:
        if (exit_code, tid, '') in groups:
            continue
        plain = CrashSignature.objects.filter(key=record_key(exit_code, tid)).first()
        if plain is not None:
            _retire_plain(plain, sorted(split_keys[(exit_code, tid)]))
            retired += 1
    summary['retired'] = retired
    summary['classes'] = dict(summary['classes'])
    return summary


def _inherit_from_plain(sig, exit_code, tid, stage):
    """A new stage entry takes from the task's plain entry what belongs
    to its stage: the trace when the trace's stage is this one; the
    reproductions of jobs whose stage is this one, with the outcome, the
    verdict, the diagnosis marking, the assessments and the package that
    followed them."""
    plain = CrashSignature.objects.filter(key=record_key(exit_code, tid)).first()
    if plain is None:
        return
    pdata = plain.data or {}
    trace = plain.trace or {}
    if trace.get('trace_status') and stage_label(trace.get('stage')) == stage:
        sig.trace = dict(trace)
        sig.status = 'traced' if trace.get('trace_status') == 'found' else 'new'
    repro = []
    for entry in (plain.reproduction or []):
        job = EpicProdJob.objects.filter(pandaid=entry.get('pandaid'), phase=PHASE).only('data').first()
        job_stage = stage_label(((job.data if job else None) or {}).get('crash', {}).get('stage'))
        if job_stage == stage:
            repro.append(entry)
    if repro:
        sig.reproduction = repro
        sig.verdict = plain.verdict
        sig.status = plain.status if plain.status not in ('new', 'digging', 'traced') else sig.status
        sig.assessment_ids = list(plain.assessment_ids or [])
        sig.package = dict(plain.package or {})
        data = dict(sig.data or {})
        for k in ('reproduction_outcome', 'reproduction_settled_at', 'diagnosis'):
            if k in pdata:
                data[k] = pdata[k]
        sig.data = data


def _retire_plain(plain, stage_keys):
    """Retire a split task's plain entry: leave its frame group, hand its
    name in the findings to the stage entries, delete it."""
    for e in finding_entries():
        edata = e.data or {}
        keys = [str(k) for k in (edata.get('signatures') or [e.name])]
        if plain.key not in keys:
            continue
        fstage = stage_label(edata.get('stage'))
        take = [k for k in stage_keys if not fstage or k.endswith(':' + fstage)] or stage_keys
        new_keys = [k for k in keys if k != plain.key] + [k for k in take if k not in keys]
        set_finding(e.name, {'signatures': new_keys}, changed_by='inventory:split')
    frame_key_ = (plain.data or {}).get('member_of')
    plain.delete()
    if frame_key_:
        frame = CrashSignature.objects.filter(key=frame_key_).first()
        if frame is not None:
            remerge_frame(frame)


# ------------------------------------------------------------ memory kills

# The payload stage a job's digest names, and its minutes from start to end.
MEMORY_STAGE_SQL = metric_keys.sql_value('stage', column='j."jobmetrics"', value='[A-Za-z_]+')
MEMORY_MINUTES_SQL = """extract(epoch FROM (j."endtime" - j."starttime")) / 60.0"""
MEMORY_MECHANISM_SQL = """CASE WHEN j."piloterrorcode" = 1212 THEN 'cgroup'
                              WHEN j."piloterrorcode" = 1201 THEN 'eviction'
                              ELSE 'sigkill' END"""


def memory_kill_sql():
    """The condition selecting a memory kill among failed jobs (alias
    ``j``) and its parameters (SEGFAULT_DIAGNOSIS.md, Memory kills): a
    cgroup kill, the pilot's report confirmed by the payload's exit 137;
    a SIGTERM eviction, or a SIGKILL under another pilot label, whose
    peak resident memory reached the SysConfig fraction of the request.
    ``maxrss`` is kB in the record, ``minramcount`` MB."""
    frac = thresholds()['segfault_memory_rss_fraction']
    sql = """((j."piloterrorcode" = 1212 AND j."piloterrordiag" ILIKE '%%out of memory%%'
               AND j."transexitcode" = '137')
              OR (j."piloterrorcode" = 1201 AND j."piloterrordiag" ILIKE '%%SIGTERM%%'
                  AND j."maxrss" >= %s * j."minramcount" * 1024)
              OR (j."transexitcode" = '137' AND j."piloterrorcode" <> 1212
                  AND j."maxrss" >= %s * j."minramcount" * 1024))"""
    return sql, [frac, frac]


def _panda_rows(sql, params):
    with connections['panda'].cursor() as cur:
        cur.execute(sql, params)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def memory_tasks(since):
    """The production tasks with a memory kill recorded after ``since``;
    the builder's call, never a page's."""
    from .panda.constants import PANDA_SCHEMA
    cond, params = memory_kill_sql()
    rows = _panda_rows(
        f"""SELECT DISTINCT j."jeditaskid" FROM "{PANDA_SCHEMA}"."jobsarchived4" j
            JOIN "{PANDA_SCHEMA}"."jedi_tasks" t ON t."jeditaskid" = j."jeditaskid"
            WHERE j."jobstatus" = 'failed' AND j."modificationtime" > %s
              AND t."processingtype" = 'epicproduction' AND {cond}""",
        [since] + params)
    return sorted(int(r['jeditaskid']) for r in rows)


def _memory_aggregate(tids, by_stage, by_site=False):
    """The memory kills of the tasks over their whole life, grouped by
    task, by stage when asked, and by queue and removal when asked."""
    from .panda.constants import PANDA_SCHEMA
    if not tids:
        return []
    cond, params = memory_kill_sql()
    stage = MEMORY_STAGE_SQL if by_stage else "''"
    site_cols = (f', j."computingsite" AS site, {MEMORY_MECHANISM_SQL} AS mechanism'
                 if by_site else '')
    group = '1, 2' + (', 3, 4' if by_site else '')
    return _panda_rows(
        f"""SELECT j."jeditaskid", coalesce({stage}, '') AS stage{site_cols},
                   count(*) AS kills, count(DISTINCT j."modificationhost") AS hosts,
                   percentile_cont(0.10) WITHIN GROUP (ORDER BY {MEMORY_MINUTES_SQL}) AS p10,
                   percentile_cont(0.25) WITHIN GROUP (ORDER BY {MEMORY_MINUTES_SQL}) AS p25,
                   percentile_cont(0.50) WITHIN GROUP (ORDER BY {MEMORY_MINUTES_SQL}) AS p50,
                   percentile_cont(0.75) WITHIN GROUP (ORDER BY {MEMORY_MINUTES_SQL}) AS p75,
                   percentile_cont(0.50) WITHIN GROUP (ORDER BY j."maxrss") AS rss_p50,
                   max(j."maxrss") AS rss_max,
                   percentile_cont(0.50) WITHIN GROUP (ORDER BY j."maxpss") AS pss_p50,
                   min(j."minramcount") AS req_min, max(j."minramcount") AS req_max,
                   min(j."endtime") AS first, max(j."endtime") AS last,
                   max(t."taskname") AS taskname
            FROM "{PANDA_SCHEMA}"."jobsarchived4" j
            JOIN "{PANDA_SCHEMA}"."jedi_tasks" t ON t."jeditaskid" = j."jeditaskid"
            WHERE j."jeditaskid" = ANY(%s) AND j."jobstatus" = 'failed' AND {cond}
            GROUP BY {group}""",
        [list(tids)] + params)


def _mb(kb):
    return round(float(kb) / 1024.0) if kb is not None else None


def _min(value):
    return round(float(value), 1) if value is not None else None


def _utc(dt):
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=dt_timezone.utc)


def build_memory_signatures(jeditaskids):
    """The memory signatures of the tasks, recomputed over each task's
    life from the PanDA record and upserted: one per task, or one per
    stage when the task's kills carry two or more known stages (the kills
    of no recorded stage under the plain key), as the record-level crash
    entries split. Representatives are the inventory's (it writes them
    and records them on the signature); everything a reproduction wrote
    survives. Returns a summary with the keys built."""
    import re
    from django.db.models import Q
    from pcs.manifests import _taskparams
    from pcs.models import PandaTasks
    tids = sorted({int(t) for t in jeditaskids if t})
    summary = {'signatures': 0, 'created': 0, 'retired': 0, 'keys': []}
    if not tids:
        return summary
    staged = _memory_aggregate(tids, by_stage=True)
    stages_by_task = defaultdict(set)
    for r in staged:
        if r['stage']:
            stages_by_task[int(r['jeditaskid'])].add(stage_label(r['stage']))
    split = {tid for tid, s in stages_by_task.items() if len(s) >= 2}
    whole = [t for t in tids if t not in split]
    groups = {}
    for r in staged:
        if int(r['jeditaskid']) in split:
            groups[(int(r['jeditaskid']), stage_label(r['stage']))] = r
    for r in _memory_aggregate(whole, by_stage=False):
        groups[(int(r['jeditaskid']), '')] = r
    stage_counts = defaultdict(dict)
    for r in staged:
        if r['stage']:
            stage_counts[int(r['jeditaskid'])][r['stage']] = int(r['kills'])
    sites = defaultdict(list)
    for r in _memory_aggregate(sorted(split), by_stage=True, by_site=True):
        sites[(int(r['jeditaskid']), stage_label(r['stage']))].append(r)
    for r in _memory_aggregate(whole, by_stage=False, by_site=True):
        sites[(int(r['jeditaskid']), '')].append(r)

    totals = task_totals(tids)
    prod_tasks, payload_versions = {}, {}
    for pt in PandaTasks.objects.filter(jedi_task_id__in=tids).select_related(
            'prod_task', 'prod_task__dataset', 'prod_task__prod_config',
            'prod_task__dataset__physics_tag', 'prod_task__campaign',
            'prod_task__dataset__campaign'):
        prod_tasks[pt.jedi_task_id] = pt.prod_task
        payload_versions[pt.jedi_task_id] = (pt.metadata or {}).get('payload_version', '')
    split_keys = defaultdict(list)
    for (tid, stage) in groups:
        if tid in split:
            split_keys[tid].append(memory_key(tid, stage))
    now = timezone.now()
    for (tid, stage), g in sorted(groups.items(), key=lambda kv: -int(kv[1]['kills'])):
        key = memory_key(tid, stage)
        sig = CrashSignature.objects.filter(key=key).first()
        created = sig is None
        if created:
            sig = CrashSignature(key=key, status='new')
        site_rows = sorted(sites.get((tid, stage), []), key=lambda s: -int(s['kills']))
        mechanisms = defaultdict(int)
        for s in site_rows:
            mechanisms[s['mechanism']] += int(s['kills'])
        dominant = max(mechanisms.items(), key=lambda kv: kv[1])[0] if mechanisms else 'cgroup'
        kills = int(g['kills'])
        tot = totals.get(tid, {'finished': 0, 'failed': 0})
        denom = tot['finished'] + tot['failed']
        sig.level = 'record'
        sig.class_hint = MEMORY_CLASS
        sig.exit_code = MEMORY_MECHANISMS[dominant]['exit_code']
        sig.signal = MEMORY_MECHANISMS[dominant]['signal']
        first, last = _utc(g['first']), _utc(g['last'])
        sig.tasks = [{'jeditaskid': tid, 'taskname': g['taskname'] or '', 'crashes': kills,
                      'finished': tot['finished'], 'failed': tot['failed'],
                      'first_seen': _iso(first), 'last_seen': _iso(last)}]
        sig.configuration = _configuration(prod_tasks.get(tid), payload_versions.get(tid, ''))
        m = re.search(r'"container_name":\s*"([^"]+)"', _taskparams(tid) or '')
        sig.configuration['container_image_ran'] = m.group(1) if m else ''
        sig.sites = [{'site': s['site'], 'crashes': int(s['kills']), 'hosts': int(s['hosts']),
                      'mechanism': s['mechanism'],
                      'request_mb': int(s['req_max']) if s['req_max'] is not None else None,
                      'rss_p50_mb': _mb(s['rss_p50']), 'rss_max_mb': _mb(s['rss_max'])}
                     for s in site_rows]
        sig.crashes = kills
        sig.rate = round(kills / denom, 4) if denom else None
        sig.minutes_p10, sig.minutes_p50 = _min(g['p10']), _min(g['p50'])
        sig.first_seen, sig.last_seen = first, last
        sig.rows_lost, sig.events_lost = None, None
        data = dict(sig.data or {})
        data.update({
            'kind': MEMORY_CLASS,
            'hosts': int(g['hosts']),
            'minutes_p25': _min(g['p25']), 'minutes_p75': _min(g['p75']),
            # A stage entry holds its stage; a split task's plain entry the
            # kills of no recorded stage; a whole task its one stage, if any.
            'stages': ({g['stage']: kills} if stage else {} if tid in split
                       else dict(stage_counts.get(tid, {}))),
            'memory': {
                'request_mb': [int(g['req_min']) if g['req_min'] is not None else None,
                               int(g['req_max']) if g['req_max'] is not None else None],
                'rss_p50_mb': _mb(g['rss_p50']), 'rss_max_mb': _mb(g['rss_max']),
                'pss_p50_mb': _mb(g['pss_p50']),
                'mechanisms': dict(mechanisms), 'dominant': dominant,
            },
            'rows_lost_note': 'not computed for memory kills: the killed rows are not kept per job',
            'record_built_at': _iso(now),
            'stage': stage,
            'split': tid in split,
            'split_keys': sorted(split_keys.get(tid, [])),
        })
        data.setdefault('representatives', [])
        data.setdefault('rows_resolved', 0)
        sig.data = data
        sig.updated_at = now
        sig.save()
        summary['signatures'] += 1
        summary['created'] += int(created)
        summary['keys'].append(key)
    # A signature of these tasks that the selection no longer yields goes,
    # unless a reproduction is recorded on it: the plain entry of a task
    # that now splits by stage, or a signature whose every kill the rule
    # has dropped (the pilot's stale kernel-log reports, 2026-11-12).
    built = set(summary['keys'])
    for tid in tids:
        base = memory_key(tid)
        for sig in CrashSignature.objects.filter(
                Q(key=base) | Q(key__startswith=base + ':')):
            if sig.key in built:
                continue
            if sig.reproduction:
                logger.info('memory signature %s kept: the selection no longer '
                            'yields it, but a reproduction is recorded on it', sig.key)
                continue
            sig.delete()
            summary['retired'] += 1
    return summary


def memory_signature_tasks():
    """The tasks of the memory signatures on record, so a pass rebuilds
    them under the current selection rule even when none of their jobs
    failed in its window."""
    tids = set()
    for key in CrashSignature.objects.filter(key__startswith='memory:task').values_list(
            'key', flat=True):
        head = key.split(':')[1][len('task'):]
        if head.isdigit():
            tids.add(int(head))
    return sorted(tids)


def input_fail_sql():
    """The condition selecting a bad-input failure among failed jobs
    (alias ``j``) and its parameters (SEGFAULT_DIAGNOSIS.md, Bad input):
    payload exit 1 with the simulation or reconstruction stage named as
    the stage that failed."""
    sql = f"""(j."transexitcode" = '1'
              AND j."jobmetrics" ~ '{metric_keys.regex("stage_status", "fail")}'
              AND {MEMORY_STAGE_SQL} = ANY(%s))"""
    return sql, [list(INPUT_STAGES)]


def input_tasks(since):
    """The production tasks with a bad-input failure recorded after
    ``since``; the builder's call, never a page's."""
    from .panda.constants import PANDA_SCHEMA
    cond, params = input_fail_sql()
    rows = _panda_rows(
        f"""SELECT DISTINCT j."jeditaskid" FROM "{PANDA_SCHEMA}"."jobsarchived4" j
            JOIN "{PANDA_SCHEMA}"."jedi_tasks" t ON t."jeditaskid" = j."jeditaskid"
            WHERE j."jobstatus" = 'failed' AND j."modificationtime" > %s
              AND t."processingtype" = 'epicproduction' AND {cond}""",
        [since] + params)
    return sorted(int(r['jeditaskid']) for r in rows)


def _input_aggregate(tids, by_stage, by_site=False):
    """The bad-input failures of the tasks over their whole life, grouped
    by task, by stage when asked, and by queue when asked."""
    from .panda.constants import PANDA_SCHEMA
    if not tids:
        return []
    cond, params = input_fail_sql()
    stage = MEMORY_STAGE_SQL if by_stage else "''"
    site_col = ', j."computingsite" AS site' if by_site else ''
    group = '1, 2' + (', 3' if by_site else '')
    return _panda_rows(
        f"""SELECT j."jeditaskid", coalesce({stage}, '') AS stage{site_col},
                   count(*) AS failures, count(DISTINCT j."modificationhost") AS hosts,
                   percentile_cont(0.10) WITHIN GROUP (ORDER BY {MEMORY_MINUTES_SQL}) AS p10,
                   percentile_cont(0.25) WITHIN GROUP (ORDER BY {MEMORY_MINUTES_SQL}) AS p25,
                   percentile_cont(0.50) WITHIN GROUP (ORDER BY {MEMORY_MINUTES_SQL}) AS p50,
                   percentile_cont(0.75) WITHIN GROUP (ORDER BY {MEMORY_MINUTES_SQL}) AS p75,
                   min(j."endtime") AS first, max(j."endtime") AS last,
                   max(t."taskname") AS taskname
            FROM "{PANDA_SCHEMA}"."jobsarchived4" j
            JOIN "{PANDA_SCHEMA}"."jedi_tasks" t ON t."jeditaskid" = j."jeditaskid"
            WHERE j."jeditaskid" = ANY(%s) AND j."jobstatus" = 'failed' AND {cond}
            GROUP BY {group}""",
        [list(tids)] + params)


def build_input_signatures(jeditaskids):
    """The bad-input signatures of the tasks, recomputed over each task's
    life from the PanDA record and upserted, split by stage as the memory
    signatures are. Representatives and the reading are the inventory's;
    everything a later stage wrote survives. Returns a summary with the
    keys built."""
    import re
    from pcs.manifests import _taskparams
    from pcs.models import PandaTasks
    tids = sorted({int(t) for t in jeditaskids if t})
    summary = {'signatures': 0, 'created': 0, 'retired': 0, 'keys': []}
    if not tids:
        return summary
    staged = _input_aggregate(tids, by_stage=True)
    stages_by_task = defaultdict(set)
    for r in staged:
        if r['stage']:
            stages_by_task[int(r['jeditaskid'])].add(stage_label(r['stage']))
    split = {tid for tid, s in stages_by_task.items() if len(s) >= 2}
    groups = {}
    for r in staged:
        tid = int(r['jeditaskid'])
        groups[(tid, stage_label(r['stage']) if tid in split else '')] = r
    for r in _input_aggregate([t for t in tids if t not in split], by_stage=False):
        groups[(int(r['jeditaskid']), '')] = r
    stage_counts = defaultdict(dict)
    for r in staged:
        if r['stage']:
            stage_counts[int(r['jeditaskid'])][r['stage']] = int(r['failures'])
    sites = defaultdict(list)
    for r in _input_aggregate(sorted(split), by_stage=True, by_site=True):
        sites[(int(r['jeditaskid']), stage_label(r['stage']))].append(r)
    for r in _input_aggregate([t for t in tids if t not in split], by_stage=False, by_site=True):
        sites[(int(r['jeditaskid']), '')].append(r)

    totals = task_totals(tids)
    prod_tasks, payload_versions = {}, {}
    for pt in PandaTasks.objects.filter(jedi_task_id__in=tids).select_related(
            'prod_task', 'prod_task__dataset', 'prod_task__prod_config',
            'prod_task__dataset__physics_tag', 'prod_task__campaign',
            'prod_task__dataset__campaign'):
        prod_tasks[pt.jedi_task_id] = pt.prod_task
        payload_versions[pt.jedi_task_id] = (pt.metadata or {}).get('payload_version', '')
    split_keys = defaultdict(list)
    for (tid, stage) in groups:
        if tid in split:
            split_keys[tid].append(input_key(tid, stage))
    now = timezone.now()
    for (tid, stage), g in sorted(groups.items(), key=lambda kv: -int(kv[1]['failures'])):
        key = input_key(tid, stage)
        sig = CrashSignature.objects.filter(key=key).first()
        created = sig is None
        if created:
            sig = CrashSignature(key=key, status='new')
        failures = int(g['failures'])
        tot = totals.get(tid, {'finished': 0, 'failed': 0})
        denom = tot['finished'] + tot['failed']
        sig.level = 'record'
        sig.class_hint = INPUT_CLASS
        sig.exit_code, sig.signal = 1, 0  # no signal: the stage reported its error
        first, last = _utc(g['first']), _utc(g['last'])
        sig.tasks = [{'jeditaskid': tid, 'taskname': g['taskname'] or '', 'crashes': failures,
                      'finished': tot['finished'], 'failed': tot['failed'],
                      'first_seen': _iso(first), 'last_seen': _iso(last)}]
        sig.configuration = _configuration(prod_tasks.get(tid), payload_versions.get(tid, ''))
        m = re.search(r'"container_name":\s*"([^"]+)"', _taskparams(tid) or '')
        sig.configuration['container_image_ran'] = m.group(1) if m else ''
        sig.sites = [{'site': s['site'], 'crashes': int(s['failures']), 'hosts': int(s['hosts'])}
                     for s in sorted(sites.get((tid, stage), []), key=lambda s: -int(s['failures']))]
        sig.crashes = failures
        sig.rate = round(failures / denom, 4) if denom else None
        sig.minutes_p10, sig.minutes_p50 = _min(g['p10']), _min(g['p50'])
        sig.first_seen, sig.last_seen = first, last
        sig.rows_lost, sig.events_lost = None, None
        data = dict(sig.data or {})
        data.update({
            'kind': INPUT_CLASS,
            'hosts': int(g['hosts']),
            'minutes_p25': _min(g['p25']), 'minutes_p75': _min(g['p75']),
            'stages': ({g['stage']: failures} if stage else {} if tid in split
                       else dict(stage_counts.get(tid, {}))),
            'rows_lost_note': 'not computed for bad-input failures: the failed rows are not kept per job',
            'record_built_at': _iso(now),
            'stage': stage,
            'split': tid in split,
            'split_keys': sorted(split_keys.get(tid, [])),
        })
        data.setdefault('input', {})
        data.setdefault('representatives', [])
        data.setdefault('rows_resolved', 0)
        sig.data = data
        sig.updated_at = now
        sig.save()
        summary['signatures'] += 1
        summary['created'] += int(created)
        summary['keys'].append(key)
    return summary


def _fatal_lines(text):
    """The FATAL lines a stage's program wrote, whitespace collapsed, in
    order: DDSim and Geant4 write them as '<component> FATAL +++ <text>'."""
    import re
    out = []
    for line in (text or '').splitlines():
        if re.search(r'\bFATAL\b', line):
            out.append(' '.join(line.split())[:300])
    return out


def read_input_fatal(sig, fetch=None):
    """Give a bad-input signature its reading when it has none: the FATAL
    lines of the first representative whose payload log holds any.
    ``fetch(pandaid)`` returns the payload.stdout text, by default through
    the payload-log doer, so the caller runs under the account that holds
    the Rucio proxy. Returns True when a reading was recorded
    (SEGFAULT_DIAGNOSIS.md, Bad input)."""
    data = dict(sig.data or {})
    reading = dict(data.get('input') or {})
    if reading.get('fatal'):
        return False
    if fetch is None:
        def fetch(pid):
            job = EpicProdJob.objects.filter(pandaid=int(pid)).only('jeditaskid').first()
            task = job.jeditaskid if job else None
            if not task:
                raise LookupError('the job is not in the inventory')
            scope, lfn = resolve_log_did(pid, task)
            if not lfn:
                raise LookupError('no log file on the PanDA record')
            jobdir, reason = payload_logs.run_doer(scope, lfn, task, pid)
            if jobdir is None:
                raise LookupError(reason)
            return payload_logs.member_text(task, pid, 'payload.stdout')
    for pid in data.get('representatives') or []:
        try:
            lines = _fatal_lines(fetch(pid))
        except Exception as e:                                # noqa: BLE001
            logger.warning('bad-input reading of %s from job %s failed: %s', sig.key, pid, e)
            continue
        if lines:
            reading.update({'fatal': lines[0], 'fatal_lines': lines[:5],
                            'read_from': pid, 'read_at': _iso(timezone.now())})
            data['input'] = reading
            sig.data = data
            sig.save(update_fields=['data', 'updated_at'])
            return True
    return False


# ------------------------------------------------------------ Hilog

# The job's stage-log total in MB from its digest, NULL where none.
HILOG_MB_SQL = ('(' + metric_keys.sql_value('log_mb', column='j."jobmetrics"', value='[0-9]+')
                + ')::bigint')


def hilog_job_sql():
    """The condition selecting a chatty job (alias ``j``) and its
    parameters (SEGFAULT_DIAGNOSIS.md, Hilog): a finished or failed job
    whose digest's stage-log total reached ``segfault_hilog_mb``. The LIKE
    is a cheap first cut before the pattern."""
    sql = f"""(j."jobstatus" IN ('finished', 'failed')
              AND j."jobmetrics" LIKE %s AND {HILOG_MB_SQL} >= %s)"""
    return sql, [f"%{metric_keys.name('log_mb')}=%", thresholds()['segfault_hilog_mb']]


def hilog_tasks(since):
    """The production tasks with a chatty job recorded after ``since``;
    the builder's call, never a page's."""
    from .panda.constants import PANDA_SCHEMA
    cond, params = hilog_job_sql()
    rows = _panda_rows(
        f"""SELECT DISTINCT j."jeditaskid" FROM "{PANDA_SCHEMA}"."jobsarchived4" j
            JOIN "{PANDA_SCHEMA}"."jedi_tasks" t ON t."jeditaskid" = j."jeditaskid"
            WHERE j."modificationtime" > %s
              AND t."processingtype" = 'epicproduction' AND {cond}""",
        [since] + params)
    return sorted(int(r['jeditaskid']) for r in rows)


def hilog_signature_tasks():
    """The tasks of the Hilog signatures on record, so a pass rebuilds them
    under the current threshold even when none of their jobs ended in its
    window."""
    tids = set()
    for key in CrashSignature.objects.filter(key__startswith='hilog:task').values_list(
            'key', flat=True):
        head = key.split(':')[1][len('task'):]
        if head.isdigit():
            tids.add(int(head))
    return sorted(tids)


def _hilog_aggregate(tids, by_site=False):
    """The chatty jobs of the tasks over their whole life, by task and by
    queue when asked: how many, how many failed, the hosts, the job time
    and the stage-log totals."""
    from .panda.constants import PANDA_SCHEMA
    if not tids:
        return []
    cond, params = hilog_job_sql()
    site_col = ', j."computingsite" AS site' if by_site else ''
    group = '1' + (', 2' if by_site else '')
    return _panda_rows(
        f"""SELECT j."jeditaskid"{site_col},
                   count(*) AS jobs, count(*) FILTER (WHERE j."jobstatus" = 'failed') AS failed,
                   count(DISTINCT j."modificationhost") AS hosts,
                   percentile_cont(0.10) WITHIN GROUP (ORDER BY {MEMORY_MINUTES_SQL}) AS p10,
                   percentile_cont(0.50) WITHIN GROUP (ORDER BY {MEMORY_MINUTES_SQL}) AS p50,
                   percentile_cont(0.50) WITHIN GROUP (ORDER BY {HILOG_MB_SQL}) AS mb_p50,
                   max({HILOG_MB_SQL}) AS mb_max,
                   min(j."endtime") AS first, max(j."endtime") AS last,
                   max(t."taskname") AS taskname
            FROM "{PANDA_SCHEMA}"."jobsarchived4" j
            JOIN "{PANDA_SCHEMA}"."jedi_tasks" t ON t."jeditaskid" = j."jeditaskid"
            WHERE j."jeditaskid" = ANY(%s) AND {cond}
            GROUP BY {group}""",
        [list(tids)] + params)


def build_hilog_signatures(jeditaskids):
    """The Hilog signatures of the tasks, recomputed over each task's life
    from the PanDA record and upserted, one per task; a task's signature
    the threshold no longer yields is retired unless a reproduction is
    recorded on it, as a memory signature is. Representatives are the
    inventory's; everything a later stage wrote survives. Returns a
    summary with the keys built."""
    import re
    from django.db.models import Q
    from pcs.manifests import _taskparams
    from pcs.models import PandaTasks
    tids = sorted({int(t) for t in jeditaskids if t})
    summary = {'signatures': 0, 'created': 0, 'retired': 0, 'keys': []}
    if not tids:
        return summary
    groups = {int(r['jeditaskid']): r for r in _hilog_aggregate(tids)}
    sites = defaultdict(list)
    for r in _hilog_aggregate(sorted(groups), by_site=True):
        sites[int(r['jeditaskid'])].append(r)
    totals = task_totals(sorted(groups))
    prod_tasks, payload_versions = {}, {}
    for pt in PandaTasks.objects.filter(jedi_task_id__in=sorted(groups)).select_related(
            'prod_task', 'prod_task__dataset', 'prod_task__prod_config',
            'prod_task__dataset__physics_tag', 'prod_task__campaign',
            'prod_task__dataset__campaign'):
        prod_tasks[pt.jedi_task_id] = pt.prod_task
        payload_versions[pt.jedi_task_id] = (pt.metadata or {}).get('payload_version', '')
    threshold = thresholds()['segfault_hilog_mb']
    now = timezone.now()
    for tid, g in sorted(groups.items(), key=lambda kv: -int(kv[1]['jobs'])):
        key = hilog_key(tid)
        sig = CrashSignature.objects.filter(key=key).first()
        created = sig is None
        if created:
            sig = CrashSignature(key=key, status='new')
        jobs = int(g['jobs'])
        tot = totals.get(tid, {'finished': 0, 'failed': 0})
        denom = tot['finished'] + tot['failed']
        sig.level = 'record'
        sig.class_hint = HILOG_CLASS
        sig.exit_code, sig.signal = 0, 0  # not a failure of its own: a job that wrote a lot
        first, last = _utc(g['first']), _utc(g['last'])
        sig.tasks = [{'jeditaskid': tid, 'taskname': g['taskname'] or '', 'crashes': jobs,
                      'finished': tot['finished'], 'failed': tot['failed'],
                      'first_seen': _iso(first), 'last_seen': _iso(last)}]
        sig.configuration = _configuration(prod_tasks.get(tid), payload_versions.get(tid, ''))
        m = re.search(r'"container_name":\s*"([^"]+)"', _taskparams(tid) or '')
        sig.configuration['container_image_ran'] = m.group(1) if m else ''
        sig.sites = [{'site': s['site'], 'crashes': int(s['jobs']), 'hosts': int(s['hosts'])}
                     for s in sorted(sites.get(tid, []), key=lambda s: -int(s['jobs']))]
        sig.crashes = jobs
        sig.rate = round(jobs / denom, 4) if denom else None
        sig.minutes_p10, sig.minutes_p50 = _min(g['p10']), _min(g['p50'])
        sig.first_seen, sig.last_seen = first, last
        sig.rows_lost, sig.events_lost = None, None
        data = dict(sig.data or {})
        data.update({
            'kind': HILOG_CLASS,
            'hosts': int(g['hosts']),
            'hilog': {'threshold_mb': threshold, 'failed': int(g['failed']),
                      'log_mb_p50': _min(g['mb_p50']), 'log_mb_max': int(g['mb_max'] or 0)},
            'rows_lost_note': 'not a loss: a chatty job may have delivered its output',
            'record_built_at': _iso(now),
            'stage': '',
            'split': False,
        })
        data.setdefault('representatives', [])
        data.setdefault('rows_resolved', 0)
        sig.data = data
        sig.updated_at = now
        sig.save()
        summary['signatures'] += 1
        summary['created'] += int(created)
        summary['keys'].append(key)
    built = set(summary['keys'])
    for tid in tids:
        base = hilog_key(tid)
        for sig in CrashSignature.objects.filter(Q(key=base) | Q(key__startswith=base + ':')):
            if sig.key in built:
                continue
            if sig.reproduction:
                logger.info('Hilog signature %s kept: the threshold no longer yields it, '
                            'but a reproduction is recorded on it', sig.key)
                continue
            sig.delete()
            summary['retired'] += 1
    return summary


# ------------------------------------------------- Event Service units

# A unit of an Event Service job that crashed fails alone inside a job
# that ends finished; its crash is read from the job's filed harness
# record (EpicProdJob.data['es_record'], JOB_REPORTING.md) by the forms
# its message takes (SEGFAULT_DIAGNOSIS.md, Event Service units).
ES_RESIDENT_DEATH = 'Resident simulation exited without a reply'
ES_RESIDENT_SIGNAL_RE = re.compile(r'Resident simulation died on signal (\d+)')
ES_PAYLOAD_EXIT_RE = re.compile(r'^payload exit (\d+)')
ES_STAGE_RE = re.compile(r'\bstage: \S+ (\w+) fail')
ES_SLOT_RE = re.compile(r'^slot exited -(\d+) with the unit in flight')
# A run.sh unit whose payload stopped in its resident simulation request.
ES_RESIDENT_REQUEST = 'resident_sim.py" request'
CRASH_SIGNALS = (6, 7, 8, 11)


def is_es_unit(sig):
    return getattr(sig, 'class_hint', '') == ES_CLASS


def es_unit_key(jeditaskid, stage=''):
    """An Event Service unit signature's key: the task and the stage."""
    key = f'esunit:task{int(jeditaskid)}'
    return f'{key}:{stage}' if stage else key


def es_request(unit):
    """The request a unit sent its simulation: input LFN and path, the
    zero-based first event, the event count and the request seed. The
    four fields that identify it are None where the record lacks them. A
    unit of any ranges (es_closeout.unit_ranges) has them in ``ranges``."""
    sim = unit.get('simulation') or {}
    rng = unit.get('range') or {}
    lfn = ''
    try:
        lfn = (json.loads(sim.get('source_id') or '{}') or {}).get('LFN') or ''
    except (TypeError, ValueError):
        lfn = ''
    first = sim.get('first_event')
    if first is None and rng.get('startEvent') is not None:
        first = int(rng['startEvent']) - 1
    events = sim.get('events') or unit.get('events')
    seed = sim.get('seed')
    return {'lfn': lfn or (sim.get('input_file') or '').rpartition('/')[2] or unit.get('input_lfn') or '',
            'input_file': sim.get('input_file') or '',
            'first_event': int(first) if first is not None else None,
            'events': int(events) if events else None,
            'seed': int(seed) if seed not in (None, '') else None,
            **({'ranges': [r[:2] for r in unit['ranges']]} if len(unit.get('ranges') or []) > 1 else {})}


def _request_id(req):
    return (req['lfn'], req['first_event'], req['events'], req['seed'],
            *(tuple(r) for r in req.get('ranges') or []))


def es_crash(unit):
    """(stage, signal, form) when the unit's message is a crash form
    itself, or its range failed twice in the same stage, the second time
    alone in fresh processes (form ``fatal`` when the payload reported the
    range fatal, ``repeated`` when it could not: EPICPROD_SWITCH_ES_FATAL_RANGES),
    else None. The signal is 0 where the record does not name it;
    a run.sh unit stopped in its resident request is a crash only as the
    repeat of a recorded crash request (``es_crash_units``)."""
    message = unit.get('message') or ''
    if unit.get('repeated_failure'):
        found = _es_crash_form(message)
        return (unit.get('repeated_failure'), found[1] if found else 0,
                'fatal' if unit.get('fatal') else 'repeated')
    return _es_crash_form(message)


def _es_crash_form(message):
    """The crash forms of a unit's message (es_crash)."""
    m = ES_RESIDENT_SIGNAL_RE.search(message)
    if m:
        return 'simulation', int(m.group(1)), 'resident_signal'
    if ES_RESIDENT_DEATH in message:
        return 'simulation', 0, 'resident_death'
    m = ES_PAYLOAD_EXIT_RE.match(message)
    if m and int(m.group(1)) in CRASH_EXITS:
        stage = ES_STAGE_RE.search(message)
        return (stage.group(1) if stage else ''), int(m.group(1)) - 128, 'payload_exit'
    m = ES_SLOT_RE.match(message)
    if m and int(m.group(1)) in CRASH_SIGNALS:
        return '', int(m.group(1)), 'slot_signal'
    return None


def es_crash_units(record):
    """The crashed units of one filed record (``record['failed']``) as
    (unit, stage, signal, form), and the request ids of its crash forms;
    the repeats are added by the caller against the task's crash ids."""
    out = []
    for unit in record.get('failed') or []:
        crash = es_crash(unit)
        if crash:
            out.append((unit, *crash))
    return out


def _es_records(where, params):
    """(pandaid, jeditaskid, record) for the filed Event Service records
    matching ``where``, each record cut in SQL to its failed units and
    its unit counts: a record carries every done unit (tens of thousands
    on a whole node), which the intake never reads."""
    from django.db import connection
    sql = f"""SELECT pandaid, jeditaskid,
                     data->'es_record'->'record'->'failed',
                     data->'es_record'->'record'->>'done_count',
                     data->'es_record'->'record'->>'failed_count',
                     jsonb_array_length(COALESCE(data->'es_record'->'record'->'done', '[]'::jsonb))
              FROM swf_epicprod_jobs
              WHERE data ? 'es_record' AND jeditaskid IS NOT NULL AND {where}
              ORDER BY pandaid"""
    with connection.cursor() as cur:
        cur.execute(sql, params)
        for pandaid, tid, failed, done_count, failed_count, done_len in cur.fetchall():
            if isinstance(failed, str):
                failed = json.loads(failed)
            failed = failed if isinstance(failed, list) else []
            yield int(pandaid), int(tid), {
                'failed': failed,
                'done_count': int(done_count) if done_count not in (None, '') else int(done_len or 0),
                'failed_count': int(failed_count) if failed_count not in (None, '') else len(failed)}


def es_tasks(since):
    """The tasks with a crashed unit among the Event Service jobs whose
    record was filed or updated since ``since`` (swfdb only)."""
    return sorted({tid for _p, tid, record in _es_records('updated_at >= %s', [since])
                   if es_crash_units(record)})


def _from_epoch(value):
    try:
        return datetime.fromtimestamp(float(value), tz=dt_timezone.utc)
    except (TypeError, ValueError):
        return None


def build_es_signatures(jeditaskids):
    """The Event Service unit signatures of the tasks, rebuilt from every
    filed record of each task and upserted, one per task and stage; what
    a later stage wrote (status, trace, reproductions, verdict) survives.
    Returns a summary with the keys built."""
    from pcs.models import PandaTasks
    tids = sorted({int(t) for t in jeditaskids if t})
    summary = {'signatures': 0, 'created': 0, 'units': 0, 'keys': []}
    if not tids:
        return summary
    prod_tasks, payload_versions, task_names, task_sites = {}, {}, {}, {}
    for pt in PandaTasks.objects.filter(jedi_task_id__in=tids).select_related(
            'prod_task', 'prod_task__dataset', 'prod_task__prod_config',
            'prod_task__dataset__physics_tag', 'prod_task__campaign',
            'prod_task__dataset__campaign'):
        prod_tasks[pt.jedi_task_id] = pt.prod_task
        payload_versions[pt.jedi_task_id] = (pt.metadata or {}).get('payload_version', '')
        task_names[pt.jedi_task_id] = pt.task_name
        task_sites[pt.jedi_task_id] = pt.site
    now = timezone.now()
    for tid in tids:
        units_run, jobs_filed = 0, 0
        crashes, deferred = [], []      # (pandaid, unit, stage, signal, form)
        for pandaid, _tid, record in _es_records('jeditaskid = %s', [tid]):
            jobs_filed += 1
            units_run += record['done_count'] + record['failed_count']
            found = es_crash_units(record)
            crashed = {id(c[0]) for c in found}
            for unit, stage, signal, form in found:
                crashes.append((pandaid, unit, stage, signal, form))
            for unit in record['failed']:
                if id(unit) not in crashed and ES_RESIDENT_REQUEST in (unit.get('message') or ''):
                    deferred.append((pandaid, unit))
        # A run.sh unit stopped in its resident request on a request the
        # task's records already show crashing is the same crash again.
        known = {_request_id(es_request(u)): (stage, signal) for _p, u, stage, signal, _f in crashes}
        for pandaid, unit in deferred:
            hit = known.get(_request_id(es_request(unit)))
            if hit and None not in _request_id(es_request(unit)):
                crashes.append((pandaid, unit, 'simulation', hit[1], 'resident_repeat'))
        groups = defaultdict(list)
        for c in crashes:
            groups[stage_label(c[2])].append(c)
        for stage, members in groups.items():
            key = es_unit_key(tid, stage)
            sig = CrashSignature.objects.filter(key=key).first()
            created = sig is None
            if created:
                sig = CrashSignature(key=key, status='new')
            requests = {}
            signals = defaultdict(int)
            seconds, ended = [], []
            for pandaid, unit, _stage, signal, form in members:
                req = es_request(unit)
                rid = _request_id(req)
                entry = requests.setdefault(rid, dict(req, crashes=[]))
                at = _from_epoch(unit.get('ended_at'))
                entry['crashes'].append({
                    'pandaid': pandaid, 'unit_id': unit.get('unit_id') or '',
                    'slot': unit.get('slot'), 'form': form, 'signal': signal,
                    'seconds': unit.get('wall_s'), 'ended_at': _iso(at),
                    'message': (unit.get('message') or '')[:300]})
                if signal:
                    signals[signal] += 1
                if unit.get('wall_s') is not None:
                    seconds.append(float(unit['wall_s']))
                if at:
                    ended.append(at)
            units = sorted(requests.values(), key=lambda r: (-len(r['crashes']), r['lfn'],
                                                               r['first_event'] or 0))
            for r in units:
                r['passes'] = len({c['pandaid'] for c in r['crashes']})
            signal = max(signals, key=signals.get) if signals else (sig.signal or 0)
            sig.level = 'record'
            sig.class_hint = ES_CLASS
            sig.signal = signal
            sig.exit_code = 128 + signal if signal else 0
            first, last = (min(ended), max(ended)) if ended else (None, None)
            sig.tasks = [{'jeditaskid': tid, 'taskname': task_names.get(tid, ''),
                          'crashes': len(members), 'units': units_run, 'jobs': jobs_filed,
                          'first_seen': _iso(first), 'last_seen': _iso(last)}]
            sig.configuration = _configuration(prod_tasks.get(tid), payload_versions.get(tid, ''))
            site = task_sites.get(tid) or ''
            sig.sites = ([{'site': site, 'crashes': len(members),
                           'hosts': None}] if site else [])
            sig.crashes = len(members)
            sig.rate = round(len(members) / units_run, 6) if units_run else None
            sig.minutes_p10 = _min(_percentile(seconds, 0.1) / 60.0) if seconds else None
            sig.minutes_p50 = _min(_percentile(seconds, 0.5) / 60.0) if seconds else None
            sig.first_seen, sig.last_seen = first, last
            sig.rows_lost, sig.events_lost = None, None
            data = dict(sig.data or {})
            data.update({
                'kind': ES_CLASS,
                'units': units,
                'requests': len(units),
                'stages': {_stage_name(stage): len(members)} if stage else {},
                # Ranges reported fatal are never run again: their events are lost.
                'fatal': sum(1 for m in members if m[4] == 'fatal'),
                'rows_lost_note': ("an Event Service unit's events go back to the file, except a range "
                                   "reported fatal; the loss is what no pass delivered, read from the "
                                   "task's delivery"),
                'record_built_at': _iso(now),
                'stage': stage,
                'split': False,
            })
            sig.data = data
            sig.updated_at = now
            sig.save()
            summary['signatures'] += 1
            summary['created'] += int(created)
            summary['units'] += len(members)
            summary['keys'].append(key)
    return summary


def _stage_name(label):
    """The stage a short label stands for (simu -> simulation)."""
    return next((k for k, v in STAGE_LABELS.items() if v == label), label)


# ---------------------------------------------------------- the reading

# The campaign images all live at one cvmfs path; the version is the
# information. Another image keeps its name.
IMAGE_PREFIX = '/cvmfs/singularity.opensciencegrid.org/eicweb/eic_xl:'


def _image_label(image):
    if image.startswith(IMAGE_PREFIX):
        return image[len(IMAGE_PREFIX):]
    return image.rpartition('/')[2]


def signature_summary(sig):
    """The list-row form of a signature, as the page and the tools show it."""
    memory = (sig.data or {}).get('memory') or {} if is_memory(sig) else {}
    if memory:
        mechanism = MEMORY_MECHANISMS.get(memory.get('dominant') or '', {})
        signal_name = f"killed for memory ({mechanism.get('label', 'removed')})"
    elif is_input(sig):
        fatal = ((sig.data or {}).get('input') or {}).get('fatal') or ''
        signal_name = f'stopped on its error (exit 1){": " + fatal if fatal else ""}'
    elif is_hilog(sig):
        hilog = (sig.data or {}).get('hilog') or {}
        signal_name = (f"wrote {hilog.get('log_mb_p50')} MB of stage logs (median; largest "
                       f"{hilog.get('log_mb_max')} MB, threshold {hilog.get('threshold_mb')} MB; "
                       f"{hilog.get('failed', 0)} of these jobs failed)")
    elif is_es_unit(sig) and not sig.signal:
        signal_name = 'died during its request, signal not recorded'
    else:
        signal_name = SIGNAL_NAMES.get(sig.signal, f'signal {sig.signal}')
    return {
        'key': sig.key,
        'kind': (KIND_HIMEM if is_memory(sig) else KIND_INPUT if is_input(sig)
                 else KIND_HILOG if is_hilog(sig) else KIND_SEGFAULT),
        'hilog': (sig.data or {}).get('hilog') or {} if is_hilog(sig) else {},
        'hilog_reading': (sig.data or {}).get('hilog_reading') or {} if is_hilog(sig) else {},
        'level': sig.level,
        'exit_code': sig.exit_code,
        'signal': sig.signal,
        'signal_name': signal_name,
        'memory': memory,
        'memory_measured': (sig.data or {}).get('memory_measured') or {},
        'class': sig.class_hint,
        'class_label': CLASS_LABELS.get(sig.class_hint, sig.class_hint),
        'tasks': len(sig.tasks or []),
        'task_ids': [t.get('jeditaskid') for t in (sig.tasks or [])],
        'task_names': [t.get('taskname') for t in (sig.tasks or [])],
        'configuration': sig.configuration or {},
        'image': _image_label((sig.configuration or {}).get('container_image_ran')
                              or (sig.configuration or {}).get('container_image') or ''),
        'crashes': sig.crashes,
        'rate': sig.rate,
        'rate_pct': ((f'{100 * sig.rate:.2g}%' if is_es_unit(sig) else f'{100 * sig.rate:.1f}%')
                     if sig.rate is not None else ''),
        'minutes_p10': sig.minutes_p10,
        'minutes_p50': sig.minutes_p50,
        'sites': sig.sites or [],
        'site_names': [s.get('site') for s in (sig.sites or [])],
        'hosts': (sig.data or {}).get('hosts'),
        'rows_lost': sig.rows_lost,
        'events_lost': sig.events_lost,
        'rows_lost_note': (sig.data or {}).get('rows_lost_note', ''),
        'stages': {STAGE_LABELS.get(k, k): v
                   for k, v in ((sig.data or {}).get('stages') or {}).items()},
        'status': sig.status,
        'status_label': STATUS_LABELS.get(sig.status, sig.status),
        'trace_status': (sig.trace or {}).get('trace_status', 'unknown'),
        'frame': (sig.trace or {}).get('frame', ''),
        'member_of': (sig.data or {}).get('member_of', ''),
        'members': list((sig.data or {}).get('members') or []),
        'stage': (sig.data or {}).get('stage', ''),
        'split_keys': [k for k in ((sig.data or {}).get('split_keys') or []) if k != sig.key],
        'left_frame': (sig.data or {}).get('left_frame') or {},
        # A reproduction can be formed when a crashed job has its manifest
        # row and a PCS task to run under (crashed_run); both are read at
        # the nightly record build, so a row resolved during the day counts
        # from the next build.
        'runnable': bool((sig.configuration or {}).get('prod_task')
                         and ((sig.data or {}).get('rows_resolved') or 0) > 0),
        # An Event Service unit replays on npps0 by its request, not as a
        # payload canary of a row (SEGFAULT_DIAGNOSIS.md, Event Service units).
        'es_unit': is_es_unit(sig),
        'es_requests': (sig.data or {}).get('requests') if is_es_unit(sig) else None,
        'reproduction_outcome': (sig.data or {}).get('reproduction_outcome', ''),
        'finding_anchor': '',
        'first_seen': _iso(sig.first_seen),
        'last_seen': _iso(sig.last_seen),
        'updated_at': _iso(sig.updated_at),
    }


def catalog(status=None, class_hint=None, limit=None):
    """The catalog rows, crashes descending, with the class counts."""
    qs = CrashSignature.objects.all()
    if status:
        qs = qs.filter(status=status)
    if class_hint:
        qs = qs.filter(class_hint=class_hint)
    qs = qs.order_by('-crashes', 'key')
    if limit:
        qs = qs[:int(limit)]
    rows = [signature_summary(s) for s in qs]
    # The curated finding each frame has, by signature key or by the
    # trace-level entry a member belongs to.
    anchors = finding_anchors()
    for r in rows:
        r['finding_anchor'] = anchors.get(r['key']) or anchors.get(r['member_of'] or '') or ''
    counts = defaultdict(int)
    for s in CrashSignature.objects.values_list('class_hint', flat=True):
        counts[s] += 1
    return rows, dict(counts)


def signature_detail(key, jobs_limit=200):
    """One signature with its crashed jobs, or None."""
    sig = CrashSignature.objects.filter(key=key).first()
    if sig is None:
        return None
    detail = signature_summary(sig)
    anchors = finding_anchors()
    detail['finding_anchor'] = anchors.get(sig.key) or anchors.get(detail['member_of'] or '') or ''
    detail.update({
        'tasks_detail': sig.tasks or [],
        'trace': sig.trace or {},
        'reproduction': sig.reproduction or [],
        'reproduction_outcome': (sig.data or {}).get('reproduction_outcome', ''),
        'verdict': sig.verdict,
        'assessment_ids': sig.assessment_ids or [],
        'package': sig.package or {},
        'data': sig.data or {},
        'local_repro': local_repro(sig),
        'es_units': ((sig.data or {}).get('units') or []) if is_es_unit(sig) else [],
    })
    # The reproduction attempts, execution and result apart, from the
    # shared read-only summary (monitor_app/reproductions.py); a
    # trace-level signature shows its members' attempts too. Nothing is
    # reconciled here: the canary agent does that after each collection.
    from .reproductions import attempts as _attempts, global_counts
    keys = [sig.key] + list((sig.data or {}).get('members') or [])
    detail['attempts'] = _attempts(keys=keys)
    detail['attempt_counts'] = global_counts(detail['attempts'])
    task_ids = [t.get('jeditaskid') for t in (sig.tasks or []) if t.get('jeditaskid')]
    jobs = []
    if task_ids or sig.level == 'trace':
        qs = (EpicProdJob.objects.filter(job_filter(sig))
              .only('pandaid', 'jeditaskid', 'seq_number', 'data')
              .order_by('-pandaid'))
        detail['jobs_total'] = qs.count()
        for job in qs[:jobs_limit]:
            crash = (job.data or {}).get('crash') or {}
            row = crash.get('row') or {}
            jobs.append({
                'pandaid': job.pandaid,
                'jeditaskid': job.jeditaskid,
                'seq': job.seq_number,
                'row': (f"{row.get('file', '').rpartition('/')[2]} "
                        f"chunk {row.get('ichunk')} ({row.get('nevents')} ev)"
                        if row else ''),
                'site': crash.get('computingsite', ''),
                'host': crash.get('modificationhost', ''),
                'minutes': crash.get('minutes'),
                'maxrss_mb': crash.get('maxrss_mb'),
                'request_mb': crash.get('request_mb'),
                'stage': STAGE_LABELS.get(crash.get('stage', ''), crash.get('stage', '')),
                # PanDA's times are naive UTC; stated with the zone so the
                # house formatter shows them in Eastern.
                'endtime': _iso(_parse_dt(crash.get('endtime'))),
            })
    detail['jobs'] = jobs
    return detail


def signature_for_job(pandaid):
    """The signature a crashed job belongs to, for the job page's card,
    or None. A memory signature's representative names its memory
    signature."""
    job = EpicProdJob.objects.filter(
        pandaid=pandaid, phase__in=(PHASE, MEMORY_PHASE, INPUT_PHASE, HILOG_PHASE)).only(
        'jeditaskid', 'phase', 'data').first()
    if job is None:
        # An Event Service job whose filed record carries a crashed unit.
        job = EpicProdJob.objects.filter(pandaid=pandaid, data__has_key='es_record').only(
            'jeditaskid').first()
        if job is None or not job.jeditaskid:
            return None
        from django.db.models import Q
        base = es_unit_key(job.jeditaskid)
        for sig in CrashSignature.objects.filter(Q(key=base) | Q(key__startswith=base + ':'),
                                                 class_hint=ES_CLASS):
            if any(c.get('pandaid') == int(pandaid) for u in ((sig.data or {}).get('units') or [])
                   for c in u.get('crashes') or []):
                return signature_summary(sig)
        return None
    if not job.jeditaskid:
        return None
    crash = (job.data or {}).get('crash') or {}
    if job.phase == MEMORY_PHASE:
        sig = (CrashSignature.objects.filter(
                   key=memory_key(job.jeditaskid, stage_label(crash.get('stage')))).first()
               or CrashSignature.objects.filter(key=memory_key(job.jeditaskid)).first())
        return signature_summary(sig) if sig else None
    if job.phase == HILOG_PHASE:
        sig = CrashSignature.objects.filter(key=hilog_key(job.jeditaskid)).first()
        return signature_summary(sig) if sig else None
    if job.phase == INPUT_PHASE:
        sig = (CrashSignature.objects.filter(
                   key=input_key(job.jeditaskid, stage_label(crash.get('stage')))).first()
               or CrashSignature.objects.filter(key=input_key(job.jeditaskid)).first())
        return signature_summary(sig) if sig else None
    exit_code = crash.get('exit_code')
    if not exit_code:
        return None
    sig = CrashSignature.objects.filter(
        key=record_key(exit_code, job.jeditaskid, stage_label(crash.get('stage')))).first()
    if sig is None:
        sig = CrashSignature.objects.filter(key=record_key(exit_code, job.jeditaskid)).first()
    if sig is None:
        # A trace-level merge keeps the record entry as a member.
        sig = CrashSignature.objects.filter(
            tasks__contains=[{'jeditaskid': int(job.jeditaskid)}],
            exit_code=int(exit_code)).first()
    return signature_summary(sig) if sig else None


# ---------------------------------------------------------------- the dig

def representative(sig, runnable=False):
    """The crashed job the dig reads for a signature: the one with the
    median time to death among its jobs, per ERROR_ATTRIBUTION.md's one
    representative per signature. With ``runnable``, the median among the
    jobs a reproduction can run (a resolved manifest row and a PCS task),
    since a merged signature can hold legacy attempts without a manifest
    record beside PCS attempts with one. None when no job qualifies."""
    task_ids = [t.get('jeditaskid') for t in (sig.tasks or []) if t.get('jeditaskid')]
    if not task_ids:
        return None
    timed = []
    qs = (EpicProdJob.objects.filter(job_filter(sig))
          .only('pandaid', 'jeditaskid', 'data'))
    if runnable:
        qs = qs.filter(prod_task__isnull=False, data__crash__row__isnull=False)
    for job in qs:
        crash = (job.data or {}).get('crash') or {}
        if runnable and not crash.get('row'):
            continue
        timed.append((crash.get('minutes') if crash.get('minutes') is not None else -1,
                      job.pandaid, job.jeditaskid))
    if not timed:
        return None
    timed.sort()
    _minutes, pandaid, jeditaskid = timed[len(timed) // 2]
    return pandaid, jeditaskid


def resolve_log_did(pandaid, jeditaskid):
    """(scope, lfn) of the job's log tarball from the PanDA record: the
    job's own file row while filestable4 holds it, else the task's log
    dataset contents row, whose LFN carries a ``$JEDITASKID`` placeholder.
    The builder's and the dig's call, never a page's."""
    from .panda.constants import PANDA_SCHEMA
    with connections['panda'].cursor() as cur:
        cur.execute(
            f"""SELECT "scope", "lfn" FROM "{PANDA_SCHEMA}"."filestable4"
                WHERE "pandaid" = %s AND "type" = 'log'""", [int(pandaid)])
        row = cur.fetchone()
        if row and row[1]:
            return row[0] or 'group.EIC', row[1]
        cur.execute(
            f"""SELECT c."lfn" FROM "{PANDA_SCHEMA}"."jedi_dataset_contents" c
                JOIN "{PANDA_SCHEMA}"."jedi_datasets" d
                  ON d."datasetid" = c."datasetid" AND d."jeditaskid" = c."jeditaskid"
                WHERE c."jeditaskid" = %s AND c."pandaid" = %s AND d."type" = 'log'""",
            [int(jeditaskid), int(pandaid)])
        row = cur.fetchone()
    if row and row[0]:
        return 'group.EIC', row[0].replace('$JEDITASKID', str(int(jeditaskid)))
    return None, None


def reproduction_entry(sig, pandaid):
    """The signature's reproduction request whose canary job is
    ``pandaid``, or None. A reproduction's job is not in the crash
    inventory (the canary wrapper exits 0 to keep the report), so the
    dig reaches it through this record."""
    for entry in sig.reproduction or []:
        if entry.get('canary_pandaid') and int(entry['canary_pandaid']) == int(pandaid):
            return entry
    return None


def _metatable_payload(pandaid):
    """The payload report the pilot lifted into the PanDA metatable with
    jobReport.json, for a job that finished at the server: (report or
    None, read_ok). A failed read or an unparsable record is logged and
    returns (None, False)."""
    import json
    from .panda.constants import PANDA_SCHEMA
    try:
        with connections['panda'].cursor() as cur:
            cur.execute(f'SELECT "metadata" FROM "{PANDA_SCHEMA}"."metatable" WHERE "pandaid" = %s',
                        [int(pandaid)])
            row = cur.fetchone()
    except Exception as e:                                    # noqa: BLE001
        logger.error('job %s: metatable read failed: %s', pandaid, e)
        return None, False
    meta = None
    if row and row[0]:
        try:
            meta = json.loads(row[0]) if isinstance(row[0], str) else row[0]
        except (ValueError, TypeError) as e:
            logger.error('job %s: metatable metadata unparsable: %s', pandaid, e)
            return None, False
    payload = meta.get('payload') if isinstance(meta, dict) else None
    return (payload if isinstance(payload, dict) else None), True


def report_note(pandaid):
    """(note, source) of a job's payload report: the sweep's filing on
    the job's inventory row (``payload_report``), else the PanDA
    metatable, where the pilot lifts jobReport.json for a job that
    finished at the server (a reproduction on the reference queue
    carries no log dataset, so its report reaches the record there and
    nowhere else). ('', '') when the job has none. The dig's and the
    reconciliation's call, never a page's."""
    job = EpicProdJob.objects.filter(pandaid=int(pandaid)).only('data').first()
    filed = str(((((job.data if job else None) or {}).get('payload_report') or {})
                 .get('report') or {}).get('note') or '')
    if filed.startswith('crash:'):
        return filed, 'payload_report'
    payload, ok = _metatable_payload(pandaid)
    if not ok:
        return filed, 'payload_report' if filed else ''
    note = str((payload or {}).get('note') or '')
    if note:
        return note, 'metatable'
    return filed, 'payload_report' if filed else ''


def report_logs(pandaid):
    """(logs, source) of a job's payload report: the stage-log sizes the
    report carries under the short job-metric names (EPICPROD_PAYLOAD.md,
    The job digest), from the sweep's filing, else the metatable. (None,
    '') when neither holds them. The Hilog reading's call, never a
    page's."""
    job = EpicProdJob.objects.filter(pandaid=int(pandaid)).only('data').first()
    filed = ((((job.data if job else None) or {}).get('payload_report') or {})
             .get('report') or {}).get('logs')
    if isinstance(filed, dict) and filed.get('by_program'):
        return filed, 'payload_report'
    payload, _ = _metatable_payload(pandaid)
    logs = (payload or {}).get('logs')
    if isinstance(logs, dict) and logs.get('by_program'):
        return logs, 'metatable'
    return None, ''


def read_hilog_programs(sig):
    """Give a Hilog signature its reading when it has none: which programs
    wrote the volume, bytes per program largest first, from the first
    representative whose payload report carries them (SEGFAULT_DIAGNOSIS.md,
    Hilog). Kept under ``data['hilog_reading']``, which a record rebuild
    leaves alone. Returns True when a reading was recorded."""
    data = dict(sig.data or {})
    if (data.get('hilog_reading') or {}).get('by_program'):
        return False
    for pid in data.get('representatives') or []:
        logs, source = report_logs(pid)
        if not logs:
            continue
        by_program = sorted(((str(k), int(v)) for k, v in logs['by_program'].items()
                             if isinstance(v, int)), key=lambda kv: -kv[1])
        data['hilog_reading'] = {
            'by_program': [{'program': k, 'mb': round(v / 2**20, 1)} for k, v in by_program],
            'total_mb': round(int(logs.get('bytes') or 0) / 2**20, 1),
            'read_from': pid, 'source': source, 'read_at': _iso(timezone.now())}
        sig.data = data
        sig.save(update_fields=['data', 'updated_at'])
        return True
    return False


def trace_from_report(sig, pandaid):
    """Record on the signature the trace read from a job's payload report
    when its note is a crash capture (payload 0.12 and later put the
    crashing stage's log tail there, SEGFAULT_DIAGNOSIS.md, Traces going
    forward): the dig's first source, and the reconciliation's for a
    reproduced crash. Returns the dig summary, or None when the report
    carries no crash note or no frame (the dig then falls back to the
    log tarball)."""
    from .epicprod_inventory import trace_extract
    note, source = report_note(pandaid)
    if not note.startswith('crash:'):
        return None
    result = trace_extract([note])
    if result.get('trace_status') != 'found':
        return None
    merged = record_trace(sig, result, pandaid, '')
    logger.info('segfault %s: trace read from the %s payload report of job %s',
                sig.key, source, pandaid)
    return {'key': sig.key, 'pandaid': pandaid, 'trace_status': 'found', 'source': source,
            'program': result.get('program'), 'stage': result.get('stage'),
            'frame': result.get('frame'), 'library': result.get('library'),
            'events_processed': result.get('events_processed'), 'merged_into': merged}


def frame_key(exit_code, program, frame):
    import hashlib
    digest = hashlib.sha256(f'{program}|{frame}'.encode()).hexdigest()[:12]
    return f'exit{exit_code}:frame:{digest}'


def record_trace(sig, result, pandaid, reason=''):
    """Write a dig's outcome on the signature: the trace when found, the
    status ``absent`` or ``log_unavailable`` with its reason otherwise;
    then merge into a trace-level entry when another record-level entry
    shares the crashing frame. Returns the trace-level key or None."""
    trace = dict(sig.trace or {})
    trace.update({
        'trace_status': result.get('trace_status', 'log_unavailable'),
        'program': result.get('program', ''),
        'stage': result.get('stage', ''),
        'frame': result.get('frame', ''),
        'library': result.get('library', ''),
        'frames': [f"{f['n']}: {f['function']}" + (f"  [{f['library']}]" if f.get('library') else '')
                   for f in (result.get('frames') or [])][:TRACE_MAX_FRAMES],
        'context': result.get('context') or [],
        'events_processed': result.get('events_processed'),
        'form': result.get('form', ''),
        'source_pandaid': pandaid,
        'reason': reason,
        'dug_at': _iso(timezone.now()),
    })
    sig.trace = trace
    if trace['trace_status'] == 'found' and sig.status in ('new', 'digging'):
        sig.status = 'traced'
    elif sig.status == 'digging':
        sig.status = 'new'
    sig.save(update_fields=['trace', 'status', 'updated_at'])
    if trace['trace_status'] != 'found' or sig.level != 'record':
        return None
    return merge_trace_level(sig)


def merge_trace_level(sig):
    """Record-level entries sharing a crashing frame become members of one
    trace-level entry (key exit<code>:frame:<sha>), whose counts are the
    members' sums; the members stay in the catalog at record level."""
    frame, program = (sig.trace or {}).get('frame'), (sig.trace or {}).get('program')
    if not frame:
        return None
    key = frame_key(sig.exit_code, program, frame)
    candidates = [s for s in CrashSignature.objects.filter(
        level='record', exit_code=sig.exit_code, trace__frame=frame,
        trace__program=program)]
    # A member whose reproduction settled it under another finding than
    # the frame's is that finding's crash, whatever frame its one trace
    # read (task 38864: the trace of one row's reconstruction crash, the
    # reproduced rows the dRICH simulation crash); it leaves the frame.
    merged = CrashSignature.objects.filter(key=key).first()
    frame_finding = covering_finding(merged) if merged is not None else None
    frame_fid = (frame_finding or {}).get('fid')
    members, left = [], []
    for m in candidates:
        diag = (m.data or {}).get('diagnosis') or {}
        if (diag.get('state') == 'covered' and diag.get('finding')
                and frame_fid and diag['finding'] != frame_fid):
            left.append(m)
        else:
            members.append(m)
    for m in left:
        mdata = dict(m.data or {})
        if mdata.get('member_of') == key:
            mdata['member_of'] = ''
            mdata['left_frame'] = {'key': key, 'finding': (m.data or {}).get('diagnosis', {}).get('finding')}
            m.data = mdata
            m.save(update_fields=['data', 'updated_at'])
    if len(members) < 2:
        if merged is not None and left:
            # the frame survives with what remains, or goes with its last member
            if len(members) == 1:
                _refresh_frame(merged, members)
                return key
            merged.delete()
        return None
    created = merged is None
    if created:
        merged = CrashSignature(key=key, level='trace', status='traced',
                                exit_code=sig.exit_code, signal=sig.signal)
    _refresh_frame(merged, members, sig)
    return key


def remerge_frame(frame):
    """Recompute a trace-level entry from its members as they stand now
    (after a split, a retirement, or a member leaving for another
    finding). Returns the key, or None when the frame is gone."""
    members = [m for m in CrashSignature.objects.filter(
        key__in=list((frame.data or {}).get('members') or []))]
    if not members:
        frame.delete()
        return None
    return merge_trace_level(members[0])


def _refresh_frame(merged, members, sig=None):
    """The frame entry's counts, tasks, sites and stages from its members."""
    sig = sig or members[0]
    key = merged.key
    tasks, sites, minutes = [], defaultdict(lambda: {'crashes': 0, 'hosts': 0}), []
    for m in members:
        tasks.extend(m.tasks or [])
        for s in (m.sites or []):
            sites[s['site']]['crashes'] += s.get('crashes') or 0
            # An Event Service member names no hosts (its units' records do not).
            sites[s['site']]['hosts'] += s.get('hosts') or 0
    merged.tasks = tasks
    merged.sites = sorted(({'site': k, **v} for k, v in sites.items()),
                          key=lambda s: -s['crashes'])
    merged.crashes = sum(m.crashes for m in members)
    rates = [m.rate for m in members if m.rate is not None]
    merged.rate = round(sum(rates) / len(rates), 4) if rates else None
    p10 = [m.minutes_p10 for m in members if m.minutes_p10 is not None]
    p50 = [m.minutes_p50 for m in members if m.minutes_p50 is not None]
    merged.minutes_p10 = round(sum(p10) / len(p10), 1) if p10 else None
    merged.minutes_p50 = round(sum(p50) / len(p50), 1) if p50 else None
    firsts = [m.first_seen for m in members if m.first_seen]
    lasts = [m.last_seen for m in members if m.last_seen]
    merged.first_seen = min(firsts) if firsts else None
    merged.last_seen = max(lasts) if lasts else None
    lost = [m.rows_lost for m in members if m.rows_lost is not None]
    merged.rows_lost = sum(lost) if lost else None
    ev = [m.events_lost for m in members if m.events_lost is not None]
    merged.events_lost = sum(ev) if ev else None
    classes = defaultdict(int)
    for m in members:
        classes[m.class_hint] += m.crashes
    merged.class_hint = max(classes.items(), key=lambda kv: kv[1])[0]
    merged.configuration = dict(sig.configuration or {})
    prod_tasks = sorted({(m.configuration or {}).get('prod_task', '') for m in members} - {''})
    merged.configuration['prod_task'] = (
        prod_tasks[0] if len(prod_tasks) == 1
        else f'{len(prod_tasks)} configurations' if prod_tasks else '')
    merged.configuration['prod_tasks'] = prod_tasks
    if not merged.trace:
        merged.trace = dict(sig.trace)
    data = dict(merged.data or {})
    data['members'] = sorted(m.key for m in members)
    data['hosts'] = sum((m.data or {}).get('hosts') or 0 for m in members)
    data['stages'] = {}
    for m in members:
        for stage, n in ((m.data or {}).get('stages') or {}).items():
            data['stages'][stage] = data['stages'].get(stage, 0) + n
    merged.data = data
    merged.save()
    for m in members:
        mdata = dict(m.data or {})
        if mdata.get('member_of') != key:
            mdata['member_of'] = key
            m.data = mdata
            m.save(update_fields=['data', 'updated_at'])
    return key


def remerge_frames():
    """Every trace-level entry recomputed from its members: the nightly
    pass after the record build. Returns the keys kept and gone."""
    kept, gone = [], []
    for frame in list(CrashSignature.objects.filter(level='trace')):
        if remerge_frame(frame):
            kept.append(frame.key)
        else:
            gone.append(frame.key)
    return {'kept': kept, 'gone': gone}


def dig_candidates(limit):
    """Record-level signatures never dug, largest first, for the automatic
    dig: at most ``limit`` a night so a storm is not a thousand fetches."""
    qs = (CrashSignature.objects.filter(level='record')
          .exclude(class_hint__in=(MEMORY_CLASS, ES_CLASS))
          .exclude(trace__has_key='trace_status').order_by('-crashes'))
    return list(qs[:limit])


# --------------------------------------------------------- reproduction

CANARY_QUEUE = '/queue/canary.ops'
CANARY_NAMESPACE = 'canary'
REFERENCE_QUEUE = 'BNL_NPPS_GPU'
# The second run of a reproduction is a second production-class queue
# (SEGFAULT_DIAGNOSIS.md, Reproduction, 2026-09-13): the crash-or-not
# verdict and the trace come from any queue since payload 0.14, and the
# reference queue's one slot is asked for only when the reading needs
# the host (a memory ceiling, a core dump, a stall watched live).
ELSEWHERE_QUEUE = 'UM_GREX_PanDA_1'
ELSEWHERE_FROM = {'UM_GREX_PanDA_1': 'BNL_OSG_PanDA_1'}
CRASH_EXITS = {134, 135, 136, 139}


def elsewhere_queue(origin):
    """The default second queue for a crash that happened on ``origin``."""
    return ELSEWHERE_FROM.get(origin or '', ELSEWHERE_QUEUE)


def production_stand_in(site):
    """The queue a reproduction's production run goes to: the crash's own
    queue or, when the queue record has it closed to new work, the open queue
    that shares its slots (BNL_OSG_EPIC_PROD_1 drains in place and its pool's
    open queue is BNL_OSG_PanDA_1; docs/QUEUE_REGISTRY.md). A closed queue
    with no open pool member stays as it is, and the submission then refuses
    it with the record's reason."""
    from swf_epicprod import queues as registry
    closed = registry.closed()
    if not site or site not in closed:
        return site
    for members in registry.pools().values():
        if site in members:
            for queue in members:
                if queue != site and queue not in closed:
                    return queue
    return site


def run_role(queue, origin):
    """The role a run plays in a reproduction: ``production`` on the queue
    the crash happened on, ``reference`` on the reference queue,
    ``elsewhere`` on any other queue. The last two settle the outcome the
    same way against the production run."""
    if queue == REFERENCE_QUEUE:
        return 'reference'
    if origin and queue == origin:
        return 'production'
    return 'elsewhere'


def crashed_run(sig, pandaid=None):
    """The crashed job a reproduction runs (the representative unless
    named) with its crash record, its manifest row and the row as manifest
    text. Raises ValueError with the reason when the run cannot be formed."""
    if is_es_unit(sig):
        raise ValueError('an Event Service unit is replayed on npps0 by its request: '
                         f'scripts/segfault-es-reproduce.py --key {sig.key} '
                         '(SEGFAULT_DIAGNOSIS.md, Event Service units)')
    if pandaid is None:
        rep = representative(sig, runnable=True) or representative(sig)
        if rep is None:
            raise ValueError('no crashed job on record')
        pandaid = rep[0]
    job = EpicProdJob.objects.filter(pandaid=int(pandaid), phase=sig_phase(sig)).select_related(
        'prod_task').first()
    if job is None:
        raise ValueError(f'job {pandaid} is not '
                         + ("one of the signature's representatives" if is_memory(sig)
                            else 'in the crash inventory'))
    crash = (job.data or {}).get('crash') or {}
    if job.prod_task is None:
        raise ValueError(f'job {pandaid} has no PCS task; move its task to PCS first '
                         f'(EPICPROD_RETRIES.md, Move this task to PCS)')
    row = crash.get('row')
    if not row:
        raise ValueError(f"job {pandaid}'s manifest row is unresolved; the attempt has "
                         f'no manifest record')
    return job, crash, row, manifest_line(row)


def row_start(row):
    """The zero-based position in its file of a crash row's first event:
    ``ichunk x nevents``, except on a file's short last chunk, which
    carries its own start (swf-epicprod JEDI_INTEGRATION.md, Components)."""
    start = row.get('start')
    return int(start) if start is not None else int(row['ichunk']) * int(row['nevents'])


def manifest_line(row):
    """A crash row as the manifest line the dispatcher reads: the start
    is written only on a row that does not begin at ``ichunk x nevents``."""
    line = f"{row['file']},{row['ext']},{row['nevents']},{int(row['ichunk']):04d}"
    start = row_start(row)
    if start != int(row['ichunk']) * int(row['nevents']):
        line += f",{start}"
    return line


def repro_environment(prod_task):
    """The payload environment of a run outside PanDA: the task's own
    (pcs.commands._evgen_env) with registration, the copies and the log
    upload off, so the run leaves its outputs in the working directory and
    touches no catalog."""
    from pcs.commands import _evgen_env
    env = _evgen_env(prod_task)
    env.update({'USERUCIO': 'false', 'COPYRECO': 'false', 'COPYFULL': 'false',
                'COPYLOG': 'false'})
    return env


PAYLOAD_REPO = 'https://github.com/BNLNPPS/swf-epicprod'
PAYLOAD_PATH = 'swf_epicprod/payload/run.sh'
PAYLOAD_VERSION_FILE = 'swf_epicprod/payload/VERSION'
# The JLab door and base the payload streams EVGEN input from (run.sh,
# XRDRURL and XRDRBASE defaults).
INPUT_DOOR = 'root://dtn2304.jlab.org:8443//jlab-osdf-ro/eic/EPIC/cache'


def local_repro(sig, pandaid=None):
    """The crashed job's run as a shell fragment for a reproduction by hand:
    the image, the payload environment, the input, and the payload's
    invocation with the row's arguments as the dispatcher passes them
    (evgen_job_dispatcher.run_row: EVGEN/<file>, extension, events, chunk).
    The representative job unless one is named. Returns {'error': reason}
    when the run cannot be formed."""
    try:
        job, crash, row, row_text = crashed_run(sig, pandaid)
    except ValueError as e:
        return {'error': str(e)}
    try:
        env = repro_environment(job.prod_task)
    except Exception as e:                                    # noqa: BLE001
        logger.error('segfault %s: payload environment of task %s failed: %s',
                     sig.key, job.prod_task.name, e)
        return {'error': f'payload environment of {job.prod_task.name}: {e}'}
    container = crash.get('container') or ''
    if not container:
        cfg = job.prod_task.prod_config
        container = getattr(cfg, 'container_image', '') if cfg else ''
    # The payload the job ran, from its attempt's submission record; a
    # version was set by exactly one commit (the one that wrote it into
    # payload/VERSION), which the clone resolves and checks out. An attempt
    # without one is a legacy attempt: it ran the production team's script,
    # not this payload.
    from pcs.models import PandaTasks
    attempt = PandaTasks.objects.filter(jedi_task_id=job.jeditaskid).only('metadata').first()
    payload_version = str(((attempt.metadata if attempt else None) or {}).get('payload_version') or '')
    ichunk = int(row['ichunk'])
    nevents = int(row['nevents'])
    start = row_start(row)
    input_url = f"{INPUT_DOOR}/EVGEN/{row['file']}.{row['ext']}"
    if is_memory(sig):
        mechanism = MEMORY_MECHANISMS.get(crash.get('mechanism') or '', {})
        what = (f"killed for memory ({mechanism.get('label', 'removed')}) in "
                f"{crash.get('stage') or 'the payload'} at {crash.get('maxrss_mb')} MB peak RSS "
                f"against a {crash.get('request_mb')} MB request")
    else:
        signal_name = SIGNAL_NAMES.get(crash.get('signal'), crash.get('signal'))
        what = f"the payload died on {signal_name} (exit {crash.get('exit_code')})"
    lines = [
        f"# PanDA job {job.pandaid} (task {job.jeditaskid}, {job.prod_task.name}): "
        f"{what} after {crash.get('minutes')} min at {crash.get('computingsite')}",
        f"# Image: {container or '(not on record)'}",
        "# Inside the image (eic-shell, or: apptainer exec <image> bash), in an empty directory:",
        f"git clone {PAYLOAD_REPO}",
    ]
    if payload_version:
        lines += [
            f"# The payload the job ran, {payload_version}: the commit that set that version",
            f"git -C swf-epicprod checkout $(git -C swf-epicprod log -S'{payload_version}' "
            f"--format=%H -- {PAYLOAD_VERSION_FILE} | tail -1)",
        ]
    else:
        lines += [
            "# No payload version on the attempt's record: a legacy attempt ran the production",
            "# team's script (eic/job_submission_condor), not this payload; the current payload",
            "# runs the same row through the same stages in the same image.",
        ]
    lines += ["cat > environment-manifest.sh <<'EOF'"]
    lines += [f'export {k}={v}' for k, v in env.items()]
    lines += [
        'EOF',
        (f"EPICPROD_SKIP_EVENTS={start} " if start != ichunk * nevents else '')
        + f"swf-epicprod/{PAYLOAD_PATH} EVGEN/{row['file']} {row['ext']} {nevents} {ichunk:04d}",
        f"# Input (public read): {input_url}",
        f"# Manifest row {ichunk + 1}: {nevents} events after skipping {start:,}, "
        f"seed {ichunk + 1}; outputs stay in the working directory, nothing is registered.",
    ]
    if is_memory(sig):
        lines.append("# Each stage runs under prmon: payload-report.json gives every stage's peak "
                     "memory and its growth, the prmon series beside the stage logs the curve.")
    return {'pandaid': job.pandaid, 'jeditaskid': job.jeditaskid,
            'task': job.prod_task.name, 'container': container, 'row_text': row_text,
            'payload_version': payload_version, 'input_url': input_url,
            'environment': env, 'fragment': '\n'.join(lines)}


def reproduction_plan(sig, pandaid=None):
    """What a reproduction of the signature runs: the crashed job (the
    representative unless named), its row, its PCS task, its production
    queue and that queue's memory. The production queue is the crash's own,
    or its open stand-in when that queue is closed (production_stand_in).
    Raises ValueError with the reason when the run cannot be formed."""
    job, crash, row, row_text = crashed_run(sig, pandaid)
    pandaid = job.pandaid
    crash_queue = crash.get('computingsite') or ''
    site = production_stand_in(crash_queue)
    maxrss_mb = None
    if site:
        # The queue's memory from schedconfig (the PanDA record, a table
        # read, no remote service).
        from .panda.queries import get_queue
        cfg = (get_queue(site) or {}).get('queue') or {}
        raw = cfg.get('maxrss')
        try:
            maxrss_mb = int(raw) if raw else None
        except (TypeError, ValueError):
            maxrss_mb = None
    plan = {'pandaid': int(pandaid), 'task': job.prod_task.name, 'row_text': row_text,
            'container': crash.get('container') or '',
            'production_queue': site, 'crash_queue': crash_queue,
            'elsewhere_queue': elsewhere_queue(site),
            'reference_queue': REFERENCE_QUEUE,
            'maxrss_mb': maxrss_mb, 'job_maxrss_mb': crash.get('maxrss_mb'),
            'memory': is_memory(sig), 'request_mb': crash.get('request_mb')}
    # A crash is settled by the production queue and a second production-
    # class queue; a memory kill by the production queue at the task's own
    # request and the reference queue with no limit, where the row runs to
    # its end and is measured (SEGFAULT_DIAGNOSIS.md, Memory kills).
    plan['default_queues'] = [q for q in (site, REFERENCE_QUEUE if plan['memory']
                                          else plan['elsewhere_queue']) if q]
    return plan


def _append_reproduction(key, entry):
    """Append one request entry to the signature under a row lock, so a
    request recorded meanwhile by another writer is kept."""
    from django.db import transaction
    with transaction.atomic():
        sig = CrashSignature.objects.select_for_update().get(key=key)
        sig.reproduction = list(sig.reproduction or []) + [entry]
        fields = ['reproduction', 'updated_at']
        if sig.status in ('new', 'traced', 'digging'):
            sig.status = 'reproducing'
            fields.append('status')
        sig.save(update_fields=fields)
        return sig


# The older tasks name their image by the ePIC repository's cvmfs path;
# the OSG pilots serve OSG's copy of the same tag (IMAGE_PREFIX's).
EIC_IMAGE_PREFIX = '/cvmfs/eic.opensciencegrid.org/singularity/eicweb/'
OSG_IMAGE_PREFIX = '/cvmfs/singularity.opensciencegrid.org/eicweb/'


def run_image(queue, image):
    """The image a reproduction runs at ``queue``: the crashed job's, or
    OSG's copy of the same tag when the queue's pilots refuse the job's
    ePIC repository path and serve the copy (Torre Wenaus, 2026-11-13, for
    reproductions only; SEGFAULT_DIAGNOSIS.md § 5). Returns the image and
    the image it replaces, '' when it replaces none."""
    if not image.startswith(EIC_IMAGE_PREFIX):
        return image, ''
    from swf_epicprod import queues
    capability = queues.dispatch_capabilities().get(queue)
    if not queues.image_problem(image, capability):
        return image, ''
    copy = OSG_IMAGE_PREFIX + image[len(EIC_IMAGE_PREFIX):]
    if queues.image_problem(copy, capability):
        return image, ''
    return copy, image


def reproduce(sig, pandaid, queues, mem_limits, username):
    """Queue one payload canary per queue to the canary agent for the
    crashed job's row, and record each request on the signature as it is
    sent, with the request identity the run will carry
    (monitor_app/reproductions.py). ``mem_limits`` maps queue -> MB or
    None. Returns the entries added; a send that fails after an earlier
    one succeeded leaves the earlier request on record and raises."""
    import json
    from .activemq_connection import ActiveMQConnectionManager
    from .reproductions import new_request_id
    plan = reproduction_plan(sig, pandaid)
    entries = []
    now = _iso(timezone.now())
    for queue in queues:
        request_id = new_request_id()
        msg = {'msg_type': 'payload_canary', 'namespace': CANARY_NAMESPACE,
               'task': plan['task'], 'queue': queue, 'row_text': plan['row_text'],
               'signature': sig.key, 'pandaid': plan['pandaid'],
               'request_id': request_id,
               'created_by': username or 'segfault_reproduce'}
        image, swapped_from = run_image(queue, plan.get('container') or '')
        if image:
            msg['container'] = image
        limit = mem_limits.get(queue)
        if limit:
            msg['mem_limit_mb'] = int(limit)
        sent = ActiveMQConnectionManager().send_message(CANARY_QUEUE, json.dumps(msg))
        if not sent:
            raise RuntimeError(
                'the canary agent queue could not be reached'
                + (f" (the request for {', '.join(e['queue'] for e in entries)} was sent)"
                   if entries else ''))
        entry = {'request_id': request_id, 'run_id': None,
                 'pandaid': plan['pandaid'], 'queue': queue,
                 'role': run_role(queue, plan['production_queue']),
                 'row_text': plan['row_text'], 'mem_limit_mb': limit,
                 'container': image, 'container_swapped_from': swapped_from,
                 'requested_at': now, 'requested_by': username,
                 'outcome': 'submitted', 'jedi_task_id': None,
                 'canary_pandaid': None, 'minutes': None,
                 'verdict_time': None, 'exit_code': None}
        saved = _append_reproduction(sig.key, entry)
        sig.reproduction, sig.status = saved.reproduction, saved.status
        entries.append(entry)
    return entries


def reproduction_refresh(sig):
    """Reconcile one signature's reproduction requests with their runs
    (monitor_app/reproductions.py): the canary agent's step after each
    collection, never a page read. Kept under its name for the callers
    that have it; returns True when anything changed."""
    from .reproductions import reconcile
    changed = reconcile(sig.key, queue_diagnosis=queue_diagnosis)
    sig.refresh_from_db()
    return bool(changed.get('entries') or changed.get('outcome'))


def queue_traced_studies(limit, requested_by='auto:traced'):
    """The nightly automatic study: a traced signature that no finding
    reads and no study has been asked of is studied once, largest first,
    at most ``limit`` a night, without waiting for a reproduction (a
    reproduced one is queued by the reconciliation). Each is marked
    queued before its message goes out, so a later pass never asks
    twice; a frame a finding already reads is marked covered instead,
    every night, outside the cap (no study, nothing to bound).
    Returns {'queued': [keys], 'covered': [keys]}."""
    from django.db import transaction
    out = {'queued': [], 'covered': []}
    candidates = (CrashSignature.objects.filter(level='record')
                  .exclude(status__in=('diagnosed', 'handed_off', 'fixed', 'accepted'))
                  .order_by('-crashes'))
    now = _iso(timezone.now())
    for sig in candidates:
        if (sig.trace or {}).get('trace_status') != 'found' or (sig.data or {}).get('diagnosis'):
            continue
        with transaction.atomic():
            sig = CrashSignature.objects.select_for_update().get(pk=sig.pk)
            data = dict(sig.data or {})
            if data.get('diagnosis'):
                continue
            finding = covering_finding(sig)
            if not finding and len(out['queued']) >= limit:
                continue
            if finding:
                data['diagnosis'] = {'state': 'covered', 'finding': finding['fid'],
                                     'anchor': finding['anchor'], 'requested_by': requested_by,
                                     'submitted_at': now}
                sig.verdict = f"covered by finding {finding['fid']}: {finding['title']}".strip(': ')
                sig.status = 'diagnosed'
                sig.data = data
                sig.save(update_fields=['data', 'verdict', 'status', 'updated_at'])
                out['covered'].append(sig.key)
                continue
            data['diagnosis'] = {'state': 'queued', 'requested_by': requested_by,
                                 'submitted_at': now}
            sig.data = data
            sig.save(update_fields=['data', 'updated_at'])
        if queue_diagnosis(sig.key, requested_by):
            out['queued'].append(sig.key)
        else:
            # The bus refused: unmark, so the next night asks again.
            CrashSignature.objects.filter(pk=sig.pk).update(
                data={k: v for k, v in (sig.data or {}).items() if k != 'diagnosis'})
    return out


def queue_diagnosis(key, requested_by):
    """Queue a signature's LLM study to the ops agent; reported, never
    raised (a page read must not fail on the bus)."""
    import json
    from .activemq_connection import ActiveMQConnectionManager
    try:
        sent = ActiveMQConnectionManager().send_message(
            '/queue/epicprod.ops',
            json.dumps({'msg_type': 'segfault_diagnose', 'namespace': 'prodops',
                        'key': key, 'requested_by': requested_by}))
        if not sent:
            logger.error('segfault %s: diagnosis not queued, bus unreachable', key)
        return bool(sent)
    except Exception as e:                                    # noqa: BLE001
        logger.error('segfault %s: diagnosis not queued: %s', key, e)
        return False


# --------------------------------------------------------------- findings

FINDING_KIND = 'finding'
FINDING_CONTEXT = 'segfault'
FINDING_FIELDS = ('date', 'frame', 'stage', 'title', 'class', 'action', 'standing',
                  'fix', 'notes', 'sources', 'signatures', 'model_reading',
                  'detector_components', 'detector_point', 'detector_geometry',
                  'delegations')

# Where in the detector a finding lies, for the ePIC detector model: DD4hep
# top-level detector names from the epic compact files (BeamPipeB0),
# optionally with a volume path below (BeamPipeB0/v_pipe_7); a point in
# DD4hep global coordinates, millimetres, any axis unknown left null; the
# geometry they refer to (e.g. 'epic 26.07.3 epic_craterlake').
_DETECTOR_NAME = re.compile(r'^[A-Za-z][A-Za-z0-9_]*(/[A-Za-z0-9_]+)*$')


def _clean_detector_fields(fields):
    """Check and normalize the detector fields of a finding write in place;
    ValueError names the first bad value."""
    if 'detector_components' in fields:
        names = fields['detector_components'] or []
        if isinstance(names, str):
            names = [names]
        names = [str(n).strip() for n in names if str(n).strip()]
        bad = [n for n in names if not _DETECTOR_NAME.match(n)]
        if bad:
            raise ValueError(f'detector_components: {bad[0]!r} is not a DD4hep detector '
                             'name, optionally with a volume path (BeamPipeB0/v_pipe_7)')
        fields['detector_components'] = names
    if 'detector_point' in fields:
        point = fields['detector_point']
        if point in (None, {}):
            fields['detector_point'] = None
        else:
            if not isinstance(point, dict) or set(point) - {'x', 'y', 'z'}:
                raise ValueError('detector_point: {x, y, z} in millimetres, DD4hep global '
                                 'coordinates, an unknown axis null')
            clean = {}
            for axis in ('x', 'y', 'z'):
                value = point.get(axis)
                if value is not None:
                    try:
                        value = float(value)
                    except (TypeError, ValueError):
                        raise ValueError(f'detector_point: {axis} is not a number of millimetres')
                clean[axis] = value
            if all(v is None for v in clean.values()):
                raise ValueError('detector_point: no axis given')
            fields['detector_point'] = clean
    if 'detector_geometry' in fields:
        fields['detector_geometry'] = str(fields['detector_geometry'] or '').strip()


def detector_where(f):
    """The detector fields as one line for the findings page."""
    parts = []
    names = f.get('detector_components') or []
    if names:
        parts.append(', '.join(names))
    point = f.get('detector_point') or {}
    if point:
        known = [f'{axis} {point[axis]:g} mm' for axis in ('x', 'y', 'z')
                 if point.get(axis) is not None]
        unknown = [axis for axis in ('x', 'y', 'z') if point.get(axis) is None]
        parts.append('point ' + ', '.join(known)
                     + (f" ({', '.join(unknown)} not recorded)" if unknown else ''))
    line = '; '.join(parts)
    if line and f.get('detector_geometry'):
        line += f" (geometry {f['detector_geometry']})"
    return line


def _finding_context():
    from .models import EntryContext
    ctx, _ = EntryContext.objects.get_or_create(
        name=FINDING_CONTEXT,
        defaults={'title': 'Segfault findings',
                  'description': 'The curated reading of the segfault catalog, one '
                                 'entry per crashing frame (SEGFAULT_DIAGNOSIS.md, Findings).'})
    return ctx


def finding_entries():
    """The findings as stored: Entry rows of kind finding in the segfault
    context, not archived, newest first by serial (the order they were
    written; a finding without a serial yet sorts by its creation time)."""
    from .models import Entry
    rows = list(Entry.objects.filter(kind=FINDING_KIND, context_id=FINDING_CONTEXT,
                                     archived=False, deleted_at__isnull=True))
    rows.sort(key=lambda e: (int((e.data or {}).get('serial') or 0), e.timestamp_created), reverse=True)
    return rows


def finding_id(serial):
    """The finding's permanent id as shown: f-8."""
    return f'f-{int(serial)}' if serial else ''


def _next_finding_serial(ctx):
    """The next free serial of the findings store, under the context row's
    lock so two writers never draw the same number. Serials are assigned
    once, at creation, and never reused: a finding keeps its id whatever
    is written or retired around it."""
    from .models import Entry, EntryContext
    EntryContext.objects.select_for_update().get(pk=ctx.pk)
    taken = [int((e.data or {}).get('serial') or 0)
             for e in Entry.objects.filter(kind=FINDING_KIND, context=ctx).only('data')]
    return max(taken, default=0) + 1


def set_finding(name, fields, changed_by):
    """Create or update the finding named ``name`` (the frame's catalog key,
    the trace-level entry's where one exists) with ``fields`` (FINDING_FIELDS
    plus ``what``, the reading, as the entry's content). A new finding draws
    the next permanent serial (``data['serial']``, shown as f-n). Every
    substantive change leaves an EntryVersion stamped with ``changed_by``.
    Returns the Entry and whether it was created."""
    from django.db import transaction
    from .models import Entry
    from .signals import set_changed_by
    fields = dict(fields)
    _clean_detector_fields(fields)
    set_changed_by(changed_by or 'unknown')
    with transaction.atomic():
        ctx = _finding_context()
        entry = Entry.objects.filter(kind=FINDING_KIND, context=ctx, name=name).first()
        created = entry is None
        if created:
            entry = Entry(kind=FINDING_KIND, context=ctx, name=name, status='open')
        data = dict(entry.data or {})
        for key in FINDING_FIELDS:
            if key in fields:
                data[key] = fields[key]
        data.setdefault('signatures', [name])
        if not data.get('serial'):
            data['serial'] = _next_finding_serial(ctx)
        data['updated_by'] = changed_by
        entry.data = data
        if 'title' in fields:
            entry.title = str(fields['title'] or '')
        if 'what' in fields:
            entry.content = str(fields['what'] or '')
        if 'standing' in fields:
            entry.status = str(fields['standing'] or 'open')
        entry.timestamp_modified = __import__('time').time()
        entry.save()
    log_finding = __import__('monitor_app.epicprod_logging', fromlist=['log_epicprod_action']).log_epicprod_action
    log_finding('web', 'segfault_finding_set', subject_type='crash_signature', subject_key=name,
                username=changed_by, sublevel='normal', live_default=True,
                message=f"segfault finding {'created' if created else 'updated'}: {name}: "
                        f"{entry.title}"[:300], created=int(created))
    return entry, created


def assign_finding_serials(changed_by):
    """Give every finding without a serial one, in creation order, so the
    findings written before serials existed are numbered as they were
    made. Returns [(name, serial)] assigned. Idempotent."""
    from django.db import transaction
    from .models import Entry
    from .signals import set_changed_by
    set_changed_by(changed_by or 'unknown')
    assigned = []
    with transaction.atomic():
        ctx = _finding_context()
        rows = [e for e in Entry.objects.filter(kind=FINDING_KIND, context=ctx)
                if not (e.data or {}).get('serial')]
        rows.sort(key=lambda e: (e.timestamp_created, e.id))
        for e in rows:
            data = dict(e.data or {})
            data['serial'] = _next_finding_serial(ctx)
            e.data = data
            e.save()
            assigned.append((e.name, data['serial']))
    return assigned


def findings(*, name=None, version=None, include_history=False):
    """The findings joined live to the catalog: each entry with the
    signatures it names, their crashes, tasks, configurations and loss.
    Optional history is read from immutable EntryVersion snapshots. A
    requested version must belong to the named, active segfault finding.
    Returns (entries, error); raises ValueError for an unknown version."""
    from .models import EntryVersion
    current = [e for e in finding_entries() if name is None or e.name == name]
    history = {}
    if include_history:
        for v in EntryVersion.objects.filter(entry_id__in=[e.id for e in current]).order_by('-version_num').values(
                'entry_id', 'version_num', 'timestamp', 'changed_by'):
            v['replaced_at'] = _iso(datetime.fromtimestamp(v['timestamp'], tz=dt_timezone.utc))
            history.setdefault(v['entry_id'], []).append(v)
    snapshot = None
    if version is not None:
        if name is None or not current:
            raise ValueError('No such finding version')
        snapshot = EntryVersion.objects.filter(entry=current[0], version_num=version).first()
        if snapshot is None:
            raise ValueError('No such finding version')
    entries = []
    for i, e in enumerate(current):
        source = snapshot if snapshot is not None else e
        f = source.data or {}
        keys = [str(k) for k in (f.get('signatures') or [e.name])]
        sigs = {s.key: s for s in CrashSignature.objects.filter(key__in=keys)}
        # Each crash counts once: a frame entry carries its members' sums,
        # so a member the finding also names adds nothing more.
        in_named_frame = {m for s in sigs.values() if s.level == 'trace'
                          for m in ((s.data or {}).get('members') or [])}
        rows, crashes, prod_tasks, rows_lost, events_lost = [], 0, set(), 0, 0
        for key in keys:
            s = sigs.get(key)
            if s is None:
                rows.append({'key': key, 'missing': True})
                continue
            rows.append(signature_summary(s))
            if key in in_named_frame:
                continue
            crashes += s.crashes or 0
            cfg = s.configuration or {}
            for t in cfg.get('prod_tasks') or ([cfg.get('prod_task')] if cfg.get('prod_task') else []):
                prod_tasks.add(t)
            rows_lost += s.rows_lost or 0
            events_lost += s.events_lost or 0
        serial = (e.data or {}).get('serial') or 0
        entries.append({
            'n': i + 1, 'id': e.id, 'name': e.name,
            'serial': serial, 'fid': finding_id(serial),
            'anchor': (keys[0] if keys else e.name).replace(':', '-'),
            'date': str(f.get('date') or ''), 'frame': f.get('frame', ''),
            'stage': f.get('stage', ''), 'title': source.title, 'what': (source.content or '').strip(),
            'sources': f.get('sources') or [], 'class': f.get('class', ''),
            'action': (f.get('action') or '').strip(),
            'standing': f.get('standing', '') if snapshot is not None else e.status or f.get('standing', ''),
            'fix': f.get('fix', ''), 'notes': (f.get('notes') or '').strip(),
            'model_reading': bool(f.get('model_reading')),
            'detector_components': f.get('detector_components') or [],
            'detector_point': f.get('detector_point') or None,
            'detector_geometry': f.get('detector_geometry') or '',
            'detector_where': detector_where(f),
            'updated_by': f.get('updated_by', ''), 'updated_at': _iso(
                datetime.fromtimestamp(snapshot.timestamp if snapshot is not None else e.timestamp_modified,
                                       tz=dt_timezone.utc)),
            'signatures': rows, 'crashes': crashes,
            'tasks': len({t for r in rows for t in (r.get('task_ids') or [])}),
            'configurations': sorted(prod_tasks), 'rows_lost': rows_lost, 'events_lost': events_lost,
            'delegations': list(f.get(DELEGATIONS_KEY) or []),
        })
        if include_history:
            current_keys = (e.data or {}).get('signatures') or [e.name]
            entries[-1].update({
                'versions': history.get(e.id, []),
                'version': snapshot.version_num if snapshot is not None else None,
                'replaced_by': snapshot.changed_by if snapshot is not None else '',
                'current_anchor': str(current_keys[0]).replace(':', '-'),
            })
    return entries, ''


# Delegation (swf-epicprod docs/SEGFAULT_DELEGATION.md): a finding asked of a
# person or a named group outside the operations team, kept on the finding's
# data under ``delegations`` in order of creation and versioned with it.
DELEGATIONS_KEY = 'delegations'
DELEGATION_STATES = ('delegated', 'accepted', 'answered', 'returned')
DELEGATION_OPEN = ('delegated', 'accepted')
DELEGATION_REPLIES = ('accepted', 'answered', 'returned')
DELEGATE_GROUPS_KEY = 'segfault_delegate_groups'


def delegate_groups():
    """The delegate group registry, SysConfig ``segfault_delegate_groups``
    (seeded empty on first read): ``{name: {'scope', 'conveners',
    'members'}}``, members by epicprod account name. A malformed entry is
    logged and left out."""
    raw = SysConfig.get_setting(DELEGATE_GROUPS_KEY, {})
    if not isinstance(raw, dict):
        logger.error('SysConfig %s is not an object; no delegate groups', DELEGATE_GROUPS_KEY)
        return {}
    out = {}
    for name, group in raw.items():
        if not isinstance(group, dict):
            logger.error('SysConfig %s[%r] is not an object; left out', DELEGATE_GROUPS_KEY, name)
            continue
        out[str(name)] = {'scope': str(group.get('scope') or ''),
                          'conveners': [str(u) for u in group.get('conveners') or []],
                          'members': [str(u) for u in group.get('members') or []]}
    return out


def finding_entry(ref):
    """The finding named ``ref``, or numbered by it (f-23 or 23); None when
    there is none."""
    ref = str(ref or '').strip()
    serial = ref[2:] if ref.lower().startswith('f-') else ref
    for entry in finding_entries():
        if entry.name == ref or (serial.isdigit()
                                 and int((entry.data or {}).get('serial') or 0) == int(serial)):
            return entry
    return None


def _is_account(name):
    from django.contrib.auth import get_user_model
    from .models import UserPreference
    return (get_user_model().objects.filter(username=name).exists()
            or UserPreference.objects.filter(username=name).exists())


def _log_delegation(action, entry, by, message, **fields):
    """One delegation incident (swf-epicprod docs/SEGFAULT_DELEGATION.md,
    Notices). It carries what a subscriber filters on (``delegate``,
    ``delegated_by``) and what notice routing composes from (``title``,
    ``summary``, a path-form ``url``, swf-monitor NOTICE_ROUTING.md,
    Delivery)."""
    from .epicprod_logging import log_epicprod_action
    log_epicprod_action('web', action, subject_type='crash_signature', subject_key=entry.name,
                        subject_label=fields.get('finding') or entry.name,
                        username=by, sublevel='normal', message=message[:300], **fields)


def delegate_finding(ref, delegate, ask, by):
    """Delegate the finding ``ref`` to ``delegate``, an epicprod account or
    a group of the registry, asking ``ask``. Returns the delegation with
    its finding. Raises ValueError for an unknown finding or delegate, or a
    missing ask or operator."""
    from django.db import transaction
    from uuid import uuid4
    from .models import Entry
    delegate, ask, by = (str(v or '').strip() for v in (delegate, ask, by))
    if not delegate:
        raise ValueError('a delegate is required: an epicprod account or a delegate group')
    if not ask:
        raise ValueError('an ask is required: what the delegate is asked to do')
    if not by:
        raise ValueError('the delegating operator is required')
    groups = delegate_groups()
    if delegate in groups:
        kind = 'group'
    elif _is_account(delegate):
        kind = 'person'
    else:
        raise ValueError(f'{delegate!r} is neither an epicprod account nor a delegate group '
                         f'({", ".join(sorted(groups)) or "none registered"})')
    with transaction.atomic():
        found = finding_entry(ref)
        if found is None:
            raise ValueError(f'no finding {ref!r}')
        entry = Entry.objects.select_for_update().get(pk=found.pk)
        delegation = {'id': uuid4().hex[:12], 'delegate': delegate, 'kind': kind, 'ask': ask,
                      'by': by, 'at': _iso(timezone.now()), 'state': 'delegated', 'replies': []}
        listed = list((entry.data or {}).get(DELEGATIONS_KEY) or []) + [delegation]
        set_finding(entry.name, {DELEGATIONS_KEY: listed}, by)
    fid = finding_id((entry.data or {}).get('serial'))
    _log_delegation('segfault_delegated', entry, by, f'{fid} delegated to {delegate}: {ask}',
                    delegate=delegate, delegate_kind=kind, delegated_by=by,
                    delegation=delegation['id'], finding=fid,
                    title=f'Finding {fid} delegated to {delegate}', summary=ask[:500],
                    url='/panda/segfaults/delegated/')
    return dict(delegation, finding=entry.name, fid=fid)


def reply_delegation(ref, delegation_id, state, text, by):
    """The delegate's reply to an open delegation: ``state`` accepted,
    answered or returned, with ``text`` (required to answer or return).
    Only the delegate, or a convener or member of the delegated group, may
    reply. Returns the delegation with its finding; raises ValueError
    otherwise."""
    from django.db import transaction
    from .models import Entry
    state, text, by = (str(v or '').strip() for v in (state, text, by))
    if state not in DELEGATION_REPLIES:
        raise ValueError(f'state must be one of {", ".join(DELEGATION_REPLIES)}')
    if state in ('answered', 'returned') and not text:
        raise ValueError(f'a reply that {state[:-2]}s the delegation needs its text')
    with transaction.atomic():
        found = finding_entry(ref)
        if found is None:
            raise ValueError(f'no finding {ref!r}')
        entry = Entry.objects.select_for_update().get(pk=found.pk)
        listed = [dict(d) for d in (entry.data or {}).get(DELEGATIONS_KEY) or []]
        delegation = next((d for d in listed if d.get('id') == delegation_id), None)
        if delegation is None:
            raise ValueError(f'no delegation {delegation_id!r} on {entry.name}')
        if delegation.get('state') not in DELEGATION_OPEN:
            raise ValueError(f"delegation {delegation_id} is {delegation.get('state')} and takes no reply")
        if delegation.get('kind') == 'group':
            group = delegate_groups().get(delegation['delegate'])
            allowed = set(group['conveners']) | set(group['members']) if group else set()
        else:
            allowed = {delegation['delegate']}
        if by not in allowed:
            raise ValueError(f"{by or 'an unnamed caller'} is not {delegation['delegate']} "
                             f"or a member of it, and cannot reply")
        delegation['state'] = state
        delegation['replies'] = list(delegation.get('replies') or []) + [
            {'state': state, 'text': text, 'by': by, 'at': _iso(timezone.now())}]
        set_finding(entry.name, {DELEGATIONS_KEY: listed}, by)
    fid = finding_id((entry.data or {}).get('serial'))
    _log_delegation('segfault_delegation_answered', entry, by,
                    f"{fid} delegation to {delegation['delegate']} {state} by {by}"
                    + (f': {text}' if text else ''),
                    delegate=delegation['delegate'], delegate_kind=delegation.get('kind', ''),
                    delegated_by=delegation.get('by', ''), delegation=delegation_id,
                    state=state, finding=fid,
                    title=f'Finding {fid} delegation {state} by {by}',
                    summary=(text or delegation.get('ask', ''))[:500],
                    url=f'/panda/segfaults/findings/#{fid}' if fid else '/panda/segfaults/findings/')
    return dict(delegation, finding=entry.name, fid=fid)


DELEGATION_SUMMARY_LABELS = {'open': 'Open', 'answered': 'Answered', 'returned': 'Returned',
                             'none': 'Not delegated'}
DELEGATION_SUMMARY_ORDER = ['open', 'answered', 'returned', 'none']


def delegation_summary(listed):
    """One state for a finding's delegations: open while any is delegated
    or accepted, else answered or returned as the latest stands; none
    without any."""
    if not listed:
        return 'none'
    if any(d.get('state') in DELEGATION_OPEN for d in listed):
        return 'open'
    return 'returned' if listed[-1].get('state') == 'returned' else 'answered'


def delegations_by_signature():
    """``{signature key: {'state', 'delegates', 'fid', 'anchor'}}`` for the
    signatures named by findings that carry delegations; a frame entry's
    members carry their frame's. ``delegates`` are the open delegations'
    delegates, else the latest's."""
    out = {}
    for entry in finding_entries():
        listed = (entry.data or {}).get(DELEGATIONS_KEY) or []
        if not listed:
            continue
        keys = [str(k) for k in ((entry.data or {}).get('signatures') or [entry.name])]
        summary = {'state': delegation_summary(listed),
                   'delegates': ([d['delegate'] for d in listed if d.get('state') in DELEGATION_OPEN]
                                 or [listed[-1]['delegate']]),
                   'fid': finding_id((entry.data or {}).get('serial')),
                   'anchor': keys[0].replace(':', '-')}
        members = [m for s in CrashSignature.objects.filter(key__in=keys, level='trace')
                   for m in ((s.data or {}).get('members') or [])]
        for key in keys + members:
            out.setdefault(key, summary)
    return out


def delegations(*, person=None, open_only=False):
    """Every delegation on the findings, open ones first and then newest
    first, each with its finding's name, fid and title. With ``person``,
    only those to that account or to a group that lists it."""
    groups = delegate_groups()
    mine = ({name for name, g in groups.items() if person in g['conveners'] or person in g['members']}
            | {person}) if person else None
    out = []
    for entry in finding_entries():
        for d in (entry.data or {}).get(DELEGATIONS_KEY) or []:
            if mine is not None and d.get('delegate') not in mine:
                continue
            if open_only and d.get('state') not in DELEGATION_OPEN:
                continue
            out.append(dict(d, finding=entry.name, title=entry.title,
                            fid=finding_id((entry.data or {}).get('serial'))))
    out.sort(key=lambda d: d.get('at') or '', reverse=True)
    out.sort(key=lambda d: d.get('state') not in DELEGATION_OPEN)
    return out


def finding_failure_rules():
    """Findings scoped to their task, failure mechanism and payload stage."""
    out = defaultdict(list)
    for entry in finding_entries():
        fid = finding_id((entry.data or {}).get('serial')) or entry.name
        keys = (entry.data or {}).get('signatures') or [entry.name]
        signatures = list(CrashSignature.objects.filter(key__in=keys))
        for sig in list(signatures):
            if sig.level == 'trace':
                signatures.extend(CrashSignature.objects.filter(
                    key__in=(sig.data or {}).get('members', [])))
        for sig in signatures:
            if sig.level == 'trace':
                continue
            for task in sig.tasks or []:
                if task.get('jeditaskid'):
                    out[int(task['jeditaskid'])].append({
                        'fid': fid, 'memory': is_memory(sig), 'exit_code': sig.exit_code,
                        'stage': stage_label((sig.data or {}).get('stage'))})
    return dict(out)


def matching_failure_finding(rules, *, memory, exit_code, stage):
    """A finding never exempts another failure mode of the same task."""
    for rule in rules:
        if rule['stage'] and rule['stage'] != stage_label(stage):
            continue
        if rule['memory']:
            if memory:
                return rule['fid']
        elif not memory and str(exit_code) == str(rule['exit_code']):
            return rule['fid']
    return None


def finding_task_ids():
    """{jeditaskid: finding id} for every PanDA task whose failures a
    finding explains: the tasks of each catalog signature a finding names
    (a record-level key names its task, memory:task40856:simu included).
    The pressure front's failure window leaves these tasks out, since a
    task's own crashes or memory say nothing about the queue it ran on
    (swf-epicprod CONTINUOUS_PRODUCTION.md, The tripwire)."""
    out = {}
    for e in finding_entries():
        fid = finding_id((e.data or {}).get('serial')) or e.name
        keys = [str(k) for k in ((e.data or {}).get('signatures') or [e.name])]
        for sig in CrashSignature.objects.filter(key__in=keys).only('key', 'tasks'):
            for t in sig.tasks or []:
                if t.get('jeditaskid'):
                    out.setdefault(int(t['jeditaskid']), fid)
        for key in keys:
            m = re.search(r':task(\d+)(?::|$)', key)
            if m:
                out.setdefault(int(m.group(1)), fid)
    return out


def finding_anchors():
    """{signature key: findings-page anchor} for every signature a finding
    names."""
    out = {}
    for e in finding_entries():
        keys = [str(k) for k in ((e.data or {}).get('signatures') or [e.name])]
        anchor = (keys[0] if keys else e.name).replace(':', '-')
        for k in keys:
            out[k] = anchor
    return out


def covering_finding(sig):
    """The finding that names this signature or the frame entry it merged
    under: the reading of its crash exists, so no study is owed and the
    signature is marked diagnosed by that finding once its reproduction
    settles. {'fid', 'title', 'anchor'} or None."""
    member_of = (sig.data or {}).get('member_of') or ''
    for e in finding_entries():
        keys = [str(k) for k in ((e.data or {}).get('signatures') or [e.name])]
        if sig.key in keys or (member_of and member_of in keys):
            return {'fid': finding_id((e.data or {}).get('serial')), 'title': e.title or '',
                    'anchor': (keys[0] if keys else e.name).replace(':', '-')}
    return None
