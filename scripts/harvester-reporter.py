#!/usr/bin/env python3
"""harvester-reporter.py — how the harvester's queues get work.

Runs on a harvester host (pandaharvester01, osgsub01) and posts one record
per run to swf-monitor (docs/HARVESTER_REPORTER.md): per queue, the
harvester's job fetches since the last run (asked, got, the outcome, the
last attempt), the workers it submitted and for which jobs, the worker
counts the submitter last read, the waiting-worker limit the worker
adjuster last applied; every failed call to the PanDA server by
daemon, call and error class; the age of every harvester log; the
harvester's process count; the expiry of each site compute element's
certificate; and, from the harvester's own database and its
condor logs, its launch limits per queue, its workers now, the workers
that ended in the interval with the batch system's reason for each that
did not finish, and its service metrics.

Standard library only, written to the host's Python 3.6. Every source that
cannot be read is delivered as an error field rather than dropped. The logs
are read from the position the previous run left, so each record covers
exactly the lines appended since it; a rotated log restarts from its
beginning and says so. Log times are UTC and delivered as such.

Usage::

    harvester-reporter.py                 # collect and post
    harvester-reporter.py --print         # collect and print, post nothing
    harvester-reporter.py --report-as osgsub01-harvester   # the record's host key

Configuration, from the environment or an environment file named by
--env (mode 600): SWF_MONITOR_URL, SWF_REPORT_TOKEN.
"""
import argparse
import ast
import configparser
import glob
import hashlib
import json
import os
import re
import socket
import ssl
import struct
import subprocess
import sys
import time
from datetime import datetime, timedelta

# The record's host key; --report-as overrides it.
HOST = socket.gethostname().split('.')[0]
LOG_DIR = '/var/log/harvester'
HARVESTER_CFG = '/opt/harvester/etc/panda/panda_harvester.cfg'
QUEUE_CONFIG = '/opt/harvester/etc/panda/panda_queueconfig.json'
# A second Harvester instance on this host: a queue that is offline in the
# main instance and online here is read from here.
SECOND_QUEUE_CONFIG = '/var/data/atlpan/harvester-v2/venv/etc/panda/panda_queueconfig.json'
# Worker states the harvester leaves; every other state is a live worker.
TERMINAL = ('finished', 'failed', 'cancelled', 'missed')
# Condor logs read per run (the workers that did not finish, newest first),
# the bytes read from the end of each, and the examples kept per reason.
MAX_CONDOR_LOGS = 300
CONDOR_LOG_TAIL = 256 * 1024
EXAMPLES = 3
REASONS_KEEP = 25
# The window over which the workers that did not finish are reported.
REASON_HOURS = 24
DB_TIMEOUT_S = 60
FETCHER_LOG = os.path.join(LOG_DIR, 'panda-job_fetcher.log')
SUBMITTER_LOG = os.path.join(LOG_DIR, 'panda-submitter.log')
ADJUSTER_LOG = os.path.join(LOG_DIR, 'panda-worker_adjuster.log')
CALL_LOGS = (('communicator', os.path.join(LOG_DIR, 'panda-communicator.log')),
             ('propagator', os.path.join(LOG_DIR, 'panda-propagator.log')))
DEFAULT_STATE = os.path.expanduser('~/.swf-harvester-reporter')
POST_TIMEOUT_S = 30
# The site compute elements whose host certificate is read, and the one
# record that carries them: the host whose harvester submits to them. Some
# sites admit only that host to the port.
COMPUTE_ELEMENTS = ('osg-ce-2.jlab.org:9619', 'grex-osg-ce-01.hpc.umanitoba.ca:9619')
COMPUTE_ELEMENT_HOST = 'pandaharvester01'
CE_READ_EVERY_S = 3600
CE_TIMEOUT_S = 15
# HTCondor's wire values (condor_commands.h, condor_auth.h, condor_auth_ssl.h).
CEDAR_AUTHENTICATE, CEDAR_NOP_READ = 60010, 60020
CEDAR_AUTH_SSL = 256
CEDAR_OK, CEDAR_RECEIVING = 0, 2
CEDAR_MAX_MESSAGE = 1024 * 1024
BUFFER_KEEP = 48
# A run reads at most this much of one log; more is skipped and flagged.
MAX_READ_BYTES = 64 * 1024 * 1024
RECENT_PUSHES = 50
LINE_KEEP = 400

STAMP = r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ '
GOT_RE = re.compile(STAMP + r'panda\.log\.job_fetcher: \w+\s+run <queueName=([^>]+)> '
                    r'got (\d+) jobs for prodSourceLabel=(\S+) rtype=\S+ with (.*)$')
GETTING_RE = re.compile(STAMP + r'panda\.log\.job_fetcher: \w+\s+run <queueName=([^>]+)> '
                        r'getting (\d+) jobs')
SUBMITTED_RE = re.compile(STAMP + r'panda\.log\.submitter: \w+\s+run <[^>]*queue=([^ >]+)[^>]*> '
                          r'submitted a workerID=(\d+) for PandaID=(\d+)')
STATUS_RE = re.compile(STAMP + r'panda\.log\.submitter: \w+\s+run <[^>]*queue=([^ >]+)[^>]*> '
                       r'workers status: (\{.*\})')
CHUNKS_RE = re.compile(STAMP + r'panda\.log\.submitter: \w+\s+run <[^>]*queue=([^ >]+)[^>]*> '
                       r'got (\d+) job chunks')
LIMIT_RE = re.compile(STAMP + r'panda\.log\.worker_adjuster: \w+\s+define_num_workers <site=([^>]+)> '
                      r'limiting max_queued_workers to min\(n_activated=(\d+), queue_limit=(\d+)\)')
FAILED_RE = re.compile(STAMP + r'panda\.log\.(\w+): \w+\s+(\w+).*?failed to POST with '
                       r"<class '([\w.]+)'>")
CLASS_RE = re.compile(r"<class '([\w.]+)'>:?(.*)")
URL_RE = re.compile(r'with url: (/[\w/]+)')


def now_iso():
    return datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')


def utc(stamp):
    return stamp.replace(' ', 'T') + 'Z'


# ── Log tailing from the previous run's position ─────────────────────────

def read_since(path, positions, first_run):
    """The lines appended to ``path`` since the last run, and how the
    read went. ``positions`` is the state map, updated in place. On the
    first run nothing is counted: the position is set to the end so the
    next run covers a known interval. A new inode or a shorter file is a
    rotation: the read restarts from the file's beginning."""
    info = {'bytes': 0, 'rotated': False, 'truncated': False}
    try:
        st = os.stat(path)
    except OSError as exc:
        info['error'] = 'cannot stat: {}'.format(exc)
        return [], info
    prev = positions.get(path) or {}
    offset = prev.get('offset', 0)
    if first_run or not prev:
        positions[path] = {'inode': st.st_ino, 'offset': st.st_size}
        info['first_run'] = True
        return [], info
    if prev.get('inode') != st.st_ino or offset > st.st_size:
        info['rotated'] = True
        offset = 0
    to_read = st.st_size - offset
    if to_read > MAX_READ_BYTES:
        info['truncated'] = True
        offset = st.st_size - MAX_READ_BYTES
        to_read = MAX_READ_BYTES
    lines = []
    try:
        with open(path, 'rb') as handle:
            handle.seek(offset)
            chunk = handle.read(to_read)
        # A partial final line belongs to the next run.
        end = chunk.rfind(b'\n') + 1
        lines = chunk[:end].decode('utf-8', 'replace').splitlines()
        info['bytes'] = end
        positions[path] = {'inode': st.st_ino, 'offset': offset + end}
    except OSError as exc:
        info['error'] = 'cannot read: {}'.format(exc)
    return lines, info


# ── The functions ────────────────────────────────────────────────────────

def outcome_of(text):
    """(outcome, error_class) of a fetch line's tail: ``OK  : took 4.5 sec``,
    ``No jobs in PanDA  : took ...``, or ``failed to POST with <class ...>``."""
    text = text.strip()
    if text.startswith('failed to POST with'):
        found = CLASS_RE.search(text)
        cls = found.group(1).rsplit('.', 1)[-1] if found else 'unknown'
        return text[:LINE_KEEP], cls
    return text.split(' : took')[0].strip(), None


def fetching(lines, info):
    queues = {}
    for line in lines:
        got = GOT_RE.match(line)
        if got:
            stamp, queue, n, label, tail = got.groups()
            q = queues.setdefault(queue, {'attempts': 0, 'jobs_got': 0, 'failed': 0,
                                          'errors': {}, 'asked': 0})
            outcome, cls = outcome_of(tail)
            q['attempts'] += 1
            q['jobs_got'] += int(n)
            if cls:
                q['failed'] += 1
                q['errors'][cls] = q['errors'].get(cls, 0) + 1
            q['last'] = {'at': utc(stamp), 'label': label, 'got': int(n),
                         'asked': q.get('_asking'), 'outcome': outcome,
                         'error_class': cls}
            if int(n) > 0:
                q['last_got_jobs_at'] = utc(stamp)
            continue
        asking = GETTING_RE.match(line)
        if asking:
            q = queues.setdefault(asking.group(2), {'attempts': 0, 'jobs_got': 0, 'failed': 0,
                                                    'errors': {}, 'asked': 0})
            q['_asking'] = int(asking.group(3))
            q['asked'] += int(asking.group(3))
    for q in queues.values():
        q.pop('_asking', None)
    return {'read': info, 'queues': queues}


def submission(lines, info):
    queues, pushes = {}, []
    for line in lines:
        hit = SUBMITTED_RE.match(line)
        if hit:
            stamp, queue, worker, pandaid = hit.groups()
            q = queues.setdefault(queue, {'workers_submitted': 0})
            q['workers_submitted'] += 1
            pushes.append({'at': utc(stamp), 'queue': queue,
                           'workerid': int(worker), 'pandaid': int(pandaid)})
            continue
        hit = STATUS_RE.match(line)
        if hit:
            stamp, queue, raw = hit.groups()
            q = queues.setdefault(queue, {'workers_submitted': 0})
            try:
                q['workers_status'] = ast.literal_eval(raw)
            except (ValueError, SyntaxError):
                q['workers_status'] = {'unparsed': raw[:LINE_KEEP]}
            q['workers_status_at'] = utc(stamp)
            continue
        hit = CHUNKS_RE.match(line)
        if hit:
            stamp, queue, n = hit.groups()
            q = queues.setdefault(queue, {'workers_submitted': 0})
            q['job_chunks'] = int(n)
            q['job_chunks_at'] = utc(stamp)
    return {'read': info, 'queues': queues, 'recent_pushes': pushes[-RECENT_PUSHES:],
            'pushes_in_interval': len(pushes)}


def adjustment(lines, info, last):
    """Per queue, the waiting-worker limit the worker adjuster last
    applied, with when it logged it. Harvester computes it from its running
    workers (nQueueLimitWorkerRatio, Min, Max), so pq_table's
    nQueueLimitWorker is only its cap. The adjuster logs it only in some
    cycles (on osgsub01 on 2026-10-22, in bursts half an hour apart), so
    the last value seen is kept in ``last``, the state map, and delivered
    with its time."""
    queues = last
    for line in lines:
        hit = LIMIT_RE.match(line)
        if hit:
            stamp, queue, activated, limit = hit.groups()
            queues[queue] = {'queue_limit': int(limit), 'n_activated': int(activated),
                             'at': utc(stamp)}
    return {'read': info, 'queues': queues}


def failed_calls(positions, first_run):
    out = {}
    for daemon, path in CALL_LOGS:
        lines, info = read_since(path, positions, first_run)
        counts, last = {}, None
        for line in lines:
            hit = FAILED_RE.match(line)
            if not hit:
                continue
            stamp, _logger, call, cls = hit.groups()
            # The PanDA endpoint names the call better than the logging method.
            endpoint = URL_RE.search(line)
            key = '{} {}'.format(endpoint.group(1) if endpoint else call, cls.rsplit('.', 1)[-1])
            counts[key] = counts.get(key, 0) + 1
            last = {'at': utc(stamp), 'line': line[:LINE_KEEP]}
        out[daemon] = {'read': info, 'failed': sum(counts.values()),
                       'by_call_and_class': counts, 'last': last}
    return out


def daemons():
    out, now = {}, time.time()
    for path in sorted(glob.glob(os.path.join(LOG_DIR, 'panda-*.log'))):
        try:
            st = os.stat(path)
        except OSError as exc:
            out[os.path.basename(path)] = {'error': str(exc)}
            continue
        out[os.path.basename(path)] = {'age_s': int(now - st.st_mtime), 'bytes': st.st_size}
    return out


def processes():
    try:
        done = subprocess.run(['ps', '-eo', 'args'], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
    except Exception as exc:                                  # noqa: BLE001
        return {'error': '{}: {}'.format(exc.__class__.__name__, exc)}
    rows = [r for r in done.stdout.splitlines() if 'pandaharvester' in r and 'harvester-reporter' not in r]
    return {'harvester': len(rows)}


# ── The harvester's database and condor logs ────────────────────────────

def db_conf():
    """The harvester's database settings from its configuration file."""
    parser = configparser.RawConfigParser(strict=False)
    if not parser.read(HARVESTER_CFG):
        raise RuntimeError('cannot read {}'.format(HARVESTER_CFG))
    section = parser['db']
    return {key: (section.get(key) or '').strip()
            for key in ('engine', 'host', 'port', 'user', 'password', 'schema')}


UNESCAPE_RE = re.compile(r'\\(.)')
UNESCAPE = {'n': '\n', 't': '\t', '0': '\0', '\\': '\\'}


def query(conf, sql):
    """Rows of ``sql`` from the harvester's MariaDB through the mysql client
    (standard library only), NULL as None. Raises with the client's error."""
    env = dict(os.environ, MYSQL_PWD=conf['password'])
    cmd = ['mysql', '--batch', '--skip-column-names', '-u', conf['user'],
           '-h', conf['host'] or 'localhost', '-P', conf['port'] or '3306',
           conf['schema'], '-e', sql]
    done = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True, timeout=DB_TIMEOUT_S, env=env)
    if done.returncode != 0:
        raise RuntimeError((done.stderr or 'mysql exit {}'.format(done.returncode)).strip()[:LINE_KEEP])
    rows = []
    for line in done.stdout.splitlines():
        rows.append([None if cell == 'NULL' else
                     UNESCAPE_RE.sub(lambda m: UNESCAPE.get(m.group(1), m.group(1)), cell)
                     for cell in line.split('\t')])
    return rows


def pilot_dispatch(template):
    """Dispatch capability from the actual submit template, never queue history."""
    result = {'mode': 'unknown', 'images': [], 'source': template or ''}
    try:
        with open(template) as handle:
            text = handle.read()
    except (OSError, TypeError) as exc:
        result['error'] = 'pilot template unreadable: {}'.format(exc)
        return result
    result['sha256'] = hashlib.sha256(text.encode()).hexdigest()
    images = re.findall(r'(?m)^\+EpicprodNativeImage\s*=\s*"([^"\n]+)"', text)
    images += re.findall(r'(?:^|[\s"])EPICPROD_NATIVE_IMAGE=([^\s"]+)', text)
    if images:
        images += re.findall(r'(?m)^\+SingularityImage\s*=\s*"([^"\n]+)"', text)
    images = sorted(set(images))
    mode = re.search(r'(?m)^\+EpicprodNativeMode\s*=\s*"([^"\n]+)"', text)
    if mode and mode.group(1) == 'per-job':
        try:
            if ('EPICPROD_NATIVE_DISPATCH=per-job' not in text
                    or 'EPICPROD_NATIVE_NESTING=on' not in text):
                raise ValueError('per-job mode lacks dispatch or payload-launch configuration')
            inputs = re.search(r'(?m)^transfer_input_files\s*=\s*(.*)$', text)
            launchers = [p.strip() for p in inputs.group(1).split(',')
                         if os.path.basename(p.strip()) == 'epic-native-pilot.sh'] if inputs else []
            if len(launchers) != 1:
                raise ValueError('per-job launcher is not uniquely established')
            with open(launchers[0]) as handle:
                launcher = handle.read()
            if 'EPICPROD_NATIVE_DISPATCH' not in launcher or 'unset PILOT_CONTAINER_NAME' not in launcher:
                raise ValueError('launcher does not implement per-job dispatch')
            result.update(mode='any', images=[], bootstrap_images=images,
                          launcher_sha256=hashlib.sha256(launcher.encode()).hexdigest())
        except (OSError, ValueError) as exc:
            result['error'] = 'per-job dispatch unavailable: {}'.format(exc)
        return result
    if images:
        if len(images) != 1 or any(c in images[0] for c in '{}$'):
            result['error'] = 'pilot image binding is conflicting or unresolved'
        else:
            result.update(mode='bound', images=images)
            allocation = re.search(r'(?m)^\+EpicprodImagePolicyFile\s*=\s*"([^"\n]+)"', text)
            if allocation:
                try:
                    with open(allocation.group(1)) as handle:
                        policy = json.load(handle)
                    state_path = os.path.join(os.path.dirname(allocation.group(1)), 'allocation-state.json')
                    with open(state_path) as handle:
                        state = json.load(handle)
                    until = datetime.strptime(state['valid_until'], '%Y-%m-%dT%H:%M:%SZ')
                    if (state.get('mode') != 'active' or until <= datetime.utcnow()
                            or state.get('images') != policy['images']
                            or state.get('queue') != policy['queue']):
                        raise ValueError('image allocator state is stale or disagrees with policy')
                    result.update(images=policy['images'], allocation_policy=allocation.group(1),
                                  allocation_observed_at=state['observed_at'])
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    result.update(mode='unknown', error='image allocator unavailable: {}'.format(exc))
        return result
    executable = re.search(r'(?m)^executable\s*=\s*(\S+)\s*$', text)
    wrapper = re.search(r'EPICPROD_STANDARD_WRAPPER=([^\s"]+)', text)
    legacy = ('bnlpanda.runpilot2-wrapper.sh', 'epicprod-multipilot.sh')
    if (executable and os.path.basename(executable.group(1)) in legacy
            and (not wrapper or os.path.basename(wrapper.group(1)) == legacy[0])
            and 'EpicprodNative' not in text and 'EPICPROD_NATIVE_' not in text):
        result['mode'] = 'any'
    else:
        result['error'] = 'pilot launcher image capability is not established'
    return result


def queue_status():
    """Each queue's ``queueStatus`` in the harvester queue configuration, a
    copy the queue registry checks (swf-epicprod docs/QUEUE_REGISTRY.md);
    None where an entry sets none."""
    try:
        with open(QUEUE_CONFIG) as handle:
            config = json.load(handle)
    except (OSError, ValueError) as exc:
        return {'error': 'cannot read {}: {}'.format(QUEUE_CONFIG, exc)}
    blocks = {q: b for q, b in config.items() if isinstance(b, dict)}
    result = {}
    if os.path.exists(SECOND_QUEUE_CONFIG):
        try:
            with open(SECOND_QUEUE_CONFIG) as handle:
                second = json.load(handle)
            blocks.update({q: b for q, b in second.items()
                           if isinstance(b, dict) and b.get('queueStatus') == 'online'
                           and (blocks.get(q) or {}).get('queueStatus') == 'offline'})
        except (OSError, ValueError) as exc:
            result['second_error'] = 'cannot read {}: {}'.format(SECOND_QUEUE_CONFIG, exc)
    return {**result, 'status': {q: b.get('queueStatus') for q, b in blocks.items()},
            'pilot_dispatch': {q: pilot_dispatch((b.get('submitter') or {}).get('templateFile'))
                               for q, b in blocks.items()}}


def log_roots():
    """(logBaseURL, logDir) pairs from the queue configuration: a worker's
    log URL under a base URL is the file under that directory here."""
    try:
        with open(QUEUE_CONFIG) as handle:
            config = json.load(handle)
    except (OSError, ValueError):
        return []
    pairs = set()

    def walk(node):
        if isinstance(node, dict):
            if node.get('logBaseURL') and node.get('logDir'):
                pairs.add((node['logBaseURL'].rstrip('/'), node['logDir'].rstrip('/')))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
    walk(config)
    return sorted(pairs, key=lambda p: -len(p[0]))


def local_log(url, roots):
    if not url:
        return None
    for base, directory in roots:
        if url.startswith(base):
            return directory + '/' + url[len(base):].lstrip('/')
    return None


EVENT_RE = re.compile(r'^(\d{3}) \(([\d.]+)\) (\S+ \S+) (.*)$')
# The events that end a worker or explain why it did not run on.
REASON_EVENTS = {'005', '007', '009', '012', '021', '022', '024'}


def condor_reason(path):
    """The batch system's own account of how the worker ended: the last
    terminal or hold event of its condor event log, with its detail lines
    (``Job was aborted. removed by SYSTEM_PERIODIC_REMOVE due to ...``)."""
    try:
        size = os.path.getsize(path)
        with open(path, 'rb') as handle:
            handle.seek(max(0, size - CONDOR_LOG_TAIL))
            text = handle.read().decode('utf-8', 'replace')
    except OSError as exc:
        return None, 'cannot read: {}'.format(exc)
    last, current = None, None
    for line in text.splitlines():
        hit = EVENT_RE.match(line)
        if hit:
            current = {'code': hit.group(1), 'at': hit.group(3), 'text': [hit.group(4).strip()]}
            if current['code'] in REASON_EVENTS:
                last = current
            continue
        if line.startswith('...'):
            current = None
        elif current is not None and line.strip():
            current['text'].append(line.strip())
    if last is None:
        return None, None
    reason = ' '.join(last['text'])
    return {'code': last['code'], 'at': last['at'],
            'reason': re.sub(r'\s+', ' ', reason)[:LINE_KEEP]}, None


def median(values):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2.0


def harvester_db(since, until, cache, admission_cache=None):
    """The harvester's launch limits per queue, its workers now, the workers
    that ended in (since, until], the workers that did not finish over the
    last REASON_HOURS with the batch system's reason for each, and its
    latest service metrics. Each part that cannot be read is an error
    field."""
    out = {'window': {'since': since, 'until': until}}
    try:
        conf = db_conf()
    except Exception as exc:                                  # noqa: BLE001
        return dict(out, error='{}: {}'.format(exc.__class__.__name__, exc))

    try:
        cols = ('queue', 'site', 'job_type', 'resource_type', 'n_queue_limit_worker',
                'max_workers', 'n_new_workers', 'n_queue_limit_job', 'job_fetch_time', 'submit_time',
                'n_queue_limit_worker_ratio', 'n_queue_limit_worker_min', 'n_queue_limit_worker_max')
        rows = query(conf, 'SELECT queueName, siteName, jobType, resourceType, nQueueLimitWorker, '
                           'maxWorkers, nNewWorkers, nQueueLimitJob, jobFetchTime, submitTime, '
                           'nQueueLimitWorkerRatio, nQueueLimitWorkerMin, nQueueLimitWorkerMax FROM pq_table')
        out['launch_limits'] = [dict(zip(cols, r)) for r in rows]
    except Exception as exc:                                  # noqa: BLE001
        out['launch_limits'] = {'error': '{}: {}'.format(exc.__class__.__name__, exc)}

    try:
        rows = query(conf, "SELECT computingSite, status, COUNT(*) FROM work_table "
                           "WHERE status NOT IN ('{}') GROUP BY 1, 2".format("','".join(TERMINAL)))
        now = {}
        for site, status, n in rows:
            now.setdefault(site or '', {})[status] = int(n)
        out['workers_now'] = now
    except Exception as exc:                                  # noqa: BLE001
        out['workers_now'] = {'error': '{}: {}'.format(exc.__class__.__name__, exc)}

    try:
        rows = query(conf, "SELECT computingSite, COUNT(*) FROM work_table "
                           "WHERE startTime > '{}' AND startTime <= '{}' GROUP BY 1".format(since, until))
        out['workers_started'] = {site: int(n) for site, n in rows}
        for site in out.get('workers_now', {}):
            out['workers_started'].setdefault(site, 0)
    except Exception as exc:
        out['workers_started'] = {'error': '{}: {}'.format(exc.__class__.__name__, exc)}

    try:
        rows = query(conf, "SELECT mainKey, lastUpdate FROM cache_table WHERE mainKey IN "
                           "('job_statistics.json','job_statistics_new.json','panda_queues.json')")
        out['cache_updates'] = dict(rows)
    except Exception as exc:
        out['cache_updates'] = {'error': '{}: {}'.format(exc.__class__.__name__, exc)}

    try:
        out['workers_ended'] = workers_ended(conf, since, until)
    except Exception as exc:                                  # noqa: BLE001
        out['workers_ended'] = {'error': '{}: {}'.format(exc.__class__.__name__, exc)}

    try:
        out['admission_declines'] = admission_declines(conf, until, admission_cache if admission_cache is not None else {})
    except Exception as exc:
        out['admission_declines'] = {'error': '{}: {}'.format(exc.__class__.__name__, exc)}

    try:
        out['not_finished'] = not_finished(conf, until, cache)
    except Exception as exc:                                  # noqa: BLE001
        out['not_finished'] = {'error': '{}: {}'.format(exc.__class__.__name__, exc)}

    try:
        rows = query(conf, 'SELECT hostName, creationTime, LEFT(metrics, 2000) FROM sm_table '
                           'ORDER BY creationTime DESC LIMIT 5')
        metrics = {}
        for host, created, raw in rows:
            if host in metrics:
                continue
            try:
                value = json.loads(raw) if raw else None
            except ValueError:
                value = raw
            metrics[host or ''] = {'at': created, 'metrics': value}
        out['service_metrics'] = metrics
    except Exception as exc:                                  # noqa: BLE001
        out['service_metrics'] = {'error': '{}: {}'.format(exc.__class__.__name__, exc)}
    return out


def admission_evidence(batch_log, roots):
    """Bounded local startup evidence. No remote fetch and no secrets copied."""
    path = local_log(batch_log, roots)
    if not path:
        return {}
    stem = os.path.splitext(path)[0]
    texts = {}
    for suffix in ('.err', '.out', '.log'):
        try:
            with open(stem + suffix, 'rb') as handle:
                handle.seek(max(0, os.path.getsize(stem + suffix) - 16384))
                texts[suffix] = handle.read().decode('utf-8', 'replace')
        except OSError:
            texts[suffix] = ''
    err, out, event = texts['.err'], texts['.out'], texts['.log']
    budget = re.search(r'glidein life (-?\d+) s is under the (\d+) s a job needs; no job taken', err)
    if not budget:
        return {}
    site = re.search(r'execution queue=(.*?); minimum=', err)
    host = re.search(r'ePIC native pilot: image .*?, host ([^, ]+)', out)
    slot = re.search(r'Message from starter on (\S+):', event)
    if not slot:
        slot = re.search(r'SlotName:\s*(\S+)', event)
    busy = re.search(r'TimeSlotBusy \(s\)\s*:\s*(\d+)', event)
    execute = re.search(r'TimeExecute \(s\)\s*:\s*(\d+)', event)
    return {'reason': 'Insufficient remaining glidein lifetime; no job taken',
            'remaining_s': int(budget.group(1)), 'required_s': int(budget.group(2)),
            'execution_queue': site.group(1) if site else None,
            'node': host.group(1) if host else None,
            'slot': slot.group(1) if slot else None,
            'busy_s': int(busy.group(1)) if busy else None,
            'execute_s': int(execute.group(1)) if execute else None}


def admission_declines(conf, until, cache):
    """Native OSG pre-job exit-73 refusals over one hour, including repeat slots."""
    floor = (datetime.strptime(until, '%Y-%m-%d %H:%M:%S')
             - timedelta(hours=1)).strftime('%Y-%m-%d %H:%M:%S')
    rows = query(conf, ("SELECT workerID, batchID, computingSite, startTime, endTime, "
        "JSON_UNQUOTE(JSON_EXTRACT(workAttributes, '$.batchLog')) FROM work_table "
        "WHERE computingSite='BNL_OSG_PanDA_1' AND nativeExitCode=73 "
        "AND startTime>'{}' AND startTime<='{}' ORDER BY endTime DESC").format(floor, until))
    roots = log_roots()
    groups, samples, seen, reads = {}, [], set(), 0
    busy_total, execute_total, measured = 0, 0, 0
    for worker, batch, queue, started, ended, batch_log in rows:
        seen.add(worker)
        evidence = cache.get(worker)
        if evidence is None and reads < 4000:
            reads += 1
            evidence = admission_evidence(batch_log, roots)
            if evidence:
                cache[worker] = evidence
        evidence = evidence or {}
        key = (evidence.get('execution_queue') or 'unknown', evidence.get('node') or 'unknown',
               evidence.get('slot') or 'unknown', evidence.get('required_s'))
        group = groups.setdefault(key, {'execution_queue': key[0], 'node': key[1], 'slot': key[2],
            'count': 0, 'remaining_min_s': None, 'remaining_max_s': None,
            'required_s': evidence.get('required_s'), 'batch_log': batch_log})
        group['count'] += 1
        remaining = evidence.get('remaining_s')
        if remaining is not None:
            group['remaining_min_s'] = remaining if group['remaining_min_s'] is None else min(remaining, group['remaining_min_s'])
            group['remaining_max_s'] = remaining if group['remaining_max_s'] is None else max(remaining, group['remaining_max_s'])
        if evidence.get('busy_s') is not None:
            measured += 1
            busy_total += evidence['busy_s']
            execute_total += evidence.get('execute_s') or 0
        if len(samples) < 20:
            samples.append(dict(evidence, workerid=int(worker), batchid=batch,
                                queue=queue, started=started, ended=ended, batch_log=batch_log))
    for worker in list(cache):
        if worker not in seen:
            del cache[worker]
    ranked = sorted((row for row in groups.values() if row['required_s'] is not None),
                    key=lambda row: -row['count'])
    return {'hours': 1, 'since': floor, 'until': until, 'declined': len(rows),
            'classified': sum(row['count'] for row in ranked if row['required_s'] is not None),
            'repeated_slot_starts': sum(max(0, row['count']-1) for row in ranked if row['slot'] != 'unknown'),
            'busy_s': busy_total, 'execute_s': execute_total, 'busy_measured_workers': measured,
            'placements': ranked[:60], 'placements_total': len(ranked), 'samples': samples}


def workers_ended(conf, since, until):
    """Per site, the workers that ended in the interval, by status, and
    the median run of the finished ones."""
    rows = query(conf, (
        "SELECT computingSite, status, TIMESTAMPDIFF(SECOND, startTime, endTime) "
        "FROM work_table WHERE endTime > '{}' AND endTime <= '{}'"
    ).format(since, until))
    sites = {}
    for site, status, run_s in rows:
        s = sites.setdefault(site or '', {'ended': 0, 'by_status': {}, '_runs': []})
        s['ended'] += 1
        s['by_status'][status] = s['by_status'].get(status, 0) + 1
        # A worker removed before it ran has no run; the median is of finished workers.
        if status == 'finished' and run_s is not None and int(run_s) >= 0:
            s['_runs'].append(int(run_s))
    for s in sites.values():
        s['median_finished_run_s'] = median(s.pop('_runs'))
    return {'sites': sites, 'workers': len(rows)}


def not_finished(conf, until, cache):
    """Per site, over the REASON_HOURS before ``until``: every worker that
    did not finish, or finished with a nonzero batch exit, grouped by the
    batch system's reason, read from its condor log, else the harvester's
    diagnostic. ``cache`` (the reporter's state, workerID to reason) keeps
    a log read once; entries older than the window are dropped."""
    floor = (datetime.strptime(until, '%Y-%m-%d %H:%M:%S')
             - timedelta(hours=REASON_HOURS)).strftime('%Y-%m-%d %H:%M:%S')
    rows = query(conf, (
        "SELECT workerID, batchID, computingSite, status, nativeStatus, endTime, "
        "LEFT(diagMessage, 300), JSON_UNQUOTE(JSON_EXTRACT(workAttributes, '$.batchLog')), "
        "nodeID, computingElement, nativeExitCode FROM work_table "
        "WHERE endTime > '{}' AND endTime <= '{}' AND (status <> 'finished' "
        "OR (nativeExitCode IS NOT NULL AND nativeExitCode <> 0)) ORDER BY endTime DESC"
    ).format(floor, until))
    roots = log_roots()
    sites, logs_read, log_errors, seen = {}, 0, 0, set()
    for worker, batch, site, status, native, ended, diag, batch_log, node, ce, exit_code in rows:
        # Native OSG exit 73 is the launcher's deliberate pre-job refusal.
        # It belongs in admission telemetry, below the operational error feed.
        if (site == 'BNL_OSG_PanDA_1' and str(exit_code) == '73') or (
                status == 'cancelled' and str(exit_code) in ('143', '-15')):
            continue
        seen.add(worker)
        reason = cache.get(worker)
        if reason is None:
            path = local_log(batch_log, roots)
            found = None
            if path and logs_read < MAX_CONDOR_LOGS:
                logs_read += 1
                found, error = condor_reason(path)
                if error:
                    log_errors += 1
            if found or logs_read < MAX_CONDOR_LOGS:
                # A log not read for the run's cap is tried again next run.
                reason = {'text': (found or {}).get('reason'), 'event': (found or {}).get('code')}
                cache[worker] = reason
        text = ((reason or {}).get('text') or (diag or '').strip() or native or status)
        s = sites.setdefault(site or '', {'workers': 0, 'reasons': {}})
        s['workers'] += 1
        key = '{} | {}'.format(status, text)
        entry = s['reasons'].setdefault(key, {
            'status': status, 'native_status': native,
            'source': 'condor log' if (reason or {}).get('text') else 'harvester diagnostic',
            'event': (reason or {}).get('event'), 'reason': text, 'count': 0,
            'last_ended': ended, 'examples': []})
        entry['count'] += 1
        if len(entry['examples']) < EXAMPLES:
            entry['examples'].append({'workerid': int(worker), 'batchid': batch, 'ended': ended,
                                      'node': node, 'ce': ce, 'batch_log': batch_log})
    for worker in [w for w in cache if w not in seen]:
        del cache[worker]
    for s in sites.values():
        reasons = sorted(s['reasons'].values(), key=lambda e: -e['count'])
        s['reasons'] = reasons[:REASONS_KEEP]
        s['reasons_dropped'] = max(0, len(reasons) - REASONS_KEEP)
    return {'hours': REASON_HOURS, 'sites': sites, 'workers': sum(v['workers'] for v in sites.values()),
            'condor_logs_read': logs_read, 'condor_log_errors': log_errors}


def disk_health():
    """Local service volumes, before log or scheduler writes run out of room."""
    volumes = {}
    for mount in ('/', '/var', '/data', '/tmp'):
        try:
            st = os.statvfs(mount)
            total = st.f_blocks * st.f_frsize
            free = st.f_bavail * st.f_frsize
            volumes[mount] = {
                'device': os.stat(mount).st_dev,
                'total_bytes': total, 'free_bytes': free,
                'used_percent': round(100.0 * (total - free) / total, 1)
                if total else None}
        except FileNotFoundError as exc:
            # /data is a separate service volume only on hosts that have it.
            if mount != '/data':
                volumes[mount] = {'error': str(exc)}
        except OSError as exc:
            volumes[mount] = {'error': str(exc)}
    return {'volumes': volumes}


# ── Compute element certificates ─────────────────────────────────────────

class CedarSocket:
    """HTCondor's message framing, unencrypted: a last-packet byte, a
    four-byte length, the body; an integer is eight bytes, big-endian."""

    def __init__(self, host, port):
        self.sock = socket.create_connection((host, port), CE_TIMEOUT_S)

    def close(self):
        self.sock.close()

    def send(self, *parts):
        body = b''.join(struct.pack('!q', p) if isinstance(p, int) else p for p in parts)
        self.sock.sendall(struct.pack('!BI', 1, len(body)) + body)

    def _exactly(self, size):
        data = b''
        while len(data) < size:
            chunk = self.sock.recv(size - len(data))
            if not chunk:
                raise OSError('the compute element closed the connection')
            data += chunk
        return data

    def receive(self):
        message, last = b'', 0
        while not last:
            last, size = struct.unpack('!BI', self._exactly(5))
            if len(message) + size > CEDAR_MAX_MESSAGE:
                raise OSError('oversized message from the compute element')
            message += self._exactly(size)
        return message


def ce_certificate(host, port):
    """The certificate (DER) a compute element presents. HTCondor carries
    the TLS handshake inside its own messages, so a plain TLS client cannot
    read it. The certificate is read unverified, expired or not, and the
    connection closed once it is in hand; no credential is sent."""
    peer = CedarSocket(host, port)
    try:
        policy = ('Command = {0}'.format(CEDAR_NOP_READ),
                  'AuthCommand = {0}'.format(CEDAR_NOP_READ),
                  'AuthMethods = "SSL"', 'AuthMethodsList = "SSL"',
                  'Authentication = "REQUIRED"', 'Encryption = "OPTIONAL"',
                  'Integrity = "OPTIONAL"', 'CryptoMethods = "AES"',
                  'CryptoMethodsList = "AES"', 'OutgoingNegotiation = "REQUIRED"',
                  'Enact = "NO"', 'NewSession = "YES"', 'NegotiatedSession = true',
                  'SessionDuration = "60"', 'SessionLease = 60', 'Subsystem = "TOOL"',
                  'RemoteVersion = "$CondorVersion: 25.0.14 2026-08-30 BuildID: 947353 $"')
        # The trailing pair of empty strings are the ad's two type names.
        peer.send(CEDAR_AUTHENTICATE, len(policy),
                  b''.join(line.encode() + b'\0' for line in policy) + b'\0\0')
        peer.receive()
        peer.send(CEDAR_AUTH_SSL)
        if struct.unpack('!q', peer.receive()[:8])[0] != CEDAR_AUTH_SSL:
            raise OSError('the compute element does not offer certificate authentication')
        if struct.unpack('!q', peer.receive()[:8])[0] != CEDAR_OK:
            raise OSError('the compute element cannot present its certificate')
        peer.send(CEDAR_OK)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        tls = context.wrap_bio(incoming, outgoing, server_hostname=host)
        for _ in range(12):
            try:
                tls.do_handshake()
                return tls.getpeercert(True)
            except ssl.SSLWantReadError:
                pass
            flight = outgoing.read()
            peer.send(CEDAR_RECEIVING, len(flight), flight)
            answer = peer.receive()
            size = struct.unpack('!q', answer[8:16])[0]
            incoming.write(answer[16:16 + size])
        raise OSError('the TLS handshake did not finish')
    finally:
        peer.close()


def compute_elements(kept):
    """Per compute element, its certificate's expiry and issuer, read at
    most once an hour; ``kept`` is the state map, updated in place. A read
    that fails leaves the last good reading with the error beside it."""
    for target in [t for t in kept if t not in COMPUTE_ELEMENTS]:
        del kept[target]
    for target in COMPUTE_ELEMENTS:
        entry = kept.setdefault(target, {})
        if time.time() - entry.get('tried', 0) < CE_READ_EVERY_S:
            continue
        entry['tried'] = int(time.time())
        host, port = target.split(':')
        try:
            out = subprocess.run(
                ['openssl', 'x509', '-inform', 'DER', '-noout', '-enddate', '-issuer',
                 '-nameopt', 'RFC2253'],
                input=ce_certificate(host, int(port)), stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, timeout=CE_TIMEOUT_S, check=True).stdout.decode()
            facts = dict(line.split('=', 1) for line in out.splitlines())
            expiry = datetime.strptime(facts['notAfter'], '%b %d %H:%M:%S %Y %Z')
            entry.update(not_after=expiry.strftime('%Y-%m-%dT%H:%M:%SZ'),
                         issuer=facts['issuer'].strip(), read_at=now_iso(), error=None)
        except (OSError, ValueError, KeyError, struct.error, subprocess.SubprocessError) as exc:
            entry['error'] = '{}: {}'.format(exc.__class__.__name__, exc)[:LINE_KEEP]
    return kept


def collect(state):
    """The record this run delivers; ``state`` is advanced in place."""
    started = time.time()
    record = {'host': HOST, 'collected_at': now_iso(), 'reporter_version': '1.10',
              'health': disk_health()}
    positions = state.setdefault('positions', {})
    last_run = state.get('last_run_at')
    first_run = not last_run
    record['interval'] = {'since': last_run, 'seconds': None, 'first_run': first_run}
    if last_run:
        try:
            since = datetime.strptime(last_run, '%Y-%m-%dT%H:%M:%SZ')
            record['interval']['seconds'] = int((datetime.utcnow() - since).total_seconds())
        except ValueError:
            record['interval']['error'] = 'unparsable last_run_at'

    lines, info = read_since(FETCHER_LOG, positions, first_run)
    record['fetching'] = fetching(lines, info)
    lines, info = read_since(SUBMITTER_LOG, positions, first_run)
    record['submission'] = submission(lines, info)
    lines, info = read_since(ADJUSTER_LOG, positions, first_run)
    record['adjustment'] = adjustment(lines, info, state.setdefault('adjustment', {}))
    record['failed_calls'] = failed_calls(positions, first_run)
    record['daemons'] = daemons()
    record['processes'] = processes()
    record['queue_status'] = queue_status()
    if HOST == COMPUTE_ELEMENT_HOST:
        record['compute_elements'] = compute_elements(state.setdefault('compute_elements', {}))
    # The database window: since the previous run, or the last five
    # minutes on a first run. Harvester times are UTC.
    until = datetime.utcnow()
    since = until - timedelta(minutes=5)
    if last_run:
        try:
            since = datetime.strptime(last_run, '%Y-%m-%dT%H:%M:%SZ')
        except ValueError:
            pass
    # The reason cache rides the state; JSON keys are strings, as are the
    # worker IDs the mysql client returns.
    cache = state.setdefault('reasons', {})
    record['harvester_db'] = harvester_db(since.strftime('%Y-%m-%d %H:%M:%S'),
                                          until.strftime('%Y-%m-%d %H:%M:%S'), cache, state.setdefault('admission', {}))
    record['collect_seconds'] = round(time.time() - started, 2)
    state['last_run_at'] = record['collected_at']
    return record


# ── Delivery (the house pattern: env file, post, buffer) ─────────────────

def load_state(state_dir):
    path = os.path.join(state_dir, 'state.json')
    try:
        with open(path) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def save_state(state_dir, state):
    try:
        os.makedirs(state_dir, exist_ok=True)
        path = os.path.join(state_dir, 'state.json')
        with open(path + '.tmp', 'w') as handle:
            json.dump(state, handle)
        os.replace(path + '.tmp', path)
    except OSError as exc:
        print('could not save state: {}'.format(exc), file=sys.stderr)


def load_env(path):
    """Read KEY=value lines from an environment file, if there is one."""
    if not path or not os.path.exists(path):
        return
    with open(path) as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"\''))


def post(record, url, token):
    """Deliver one record. Returns None on success, the reason on failure."""
    import urllib.request
    body = json.dumps(record).encode('utf-8')
    endpoint = '{}/api/host-reports/{}/'.format(url.rstrip('/'), HOST)
    request = urllib.request.Request(
        endpoint, data=body, method='POST',
        headers={'Content-Type': 'application/json',
                 'Authorization': 'Token {}'.format(token)})
    # The monitor is inside the facility and serves a certificate this
    # host's trust store may not carry; the token is the authentication.
    context = ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(request, timeout=POST_TIMEOUT_S,
                                    context=context) as response:
            response.read()
        return None
    except Exception as exc:                                  # noqa: BLE001
        return '{}: {}'.format(exc.__class__.__name__, exc)


def buffered(state_dir):
    """Records held from earlier runs the monitor could not take."""
    try:
        names = sorted(os.listdir(state_dir))
    except OSError:
        return []
    return [os.path.join(state_dir, n) for n in names
            if n.startswith('record-') and n.endswith('.json')]


def buffer_record(state_dir, record):
    """Hold a record for the next run, keeping the buffer bounded."""
    try:
        os.makedirs(state_dir, exist_ok=True)
        path = os.path.join(state_dir, 'record-{}.json'.format(
            record['collected_at'].replace(':', '')))
        with open(path, 'w') as handle:
            json.dump(record, handle)
        held = buffered(state_dir)
        for stale in held[:-BUFFER_KEEP]:
            os.unlink(stale)
    except OSError as exc:
        print('could not buffer the record: {}'.format(exc), file=sys.stderr)


def main():
    global HOST
    parser = argparse.ArgumentParser()
    parser.add_argument('--print', dest='show', action='store_true',
                        help='print the record, post nothing, leave the state untouched')
    parser.add_argument('--env', default=os.path.expanduser('~/.swf-harvester-reporter.env'))
    parser.add_argument('--report-as', default=HOST,
                        help='the host key the record is stored under (default: this host)')
    parser.add_argument('--state', default=None,
                        help='state directory (default: one per host key; the home is shared across hosts)')
    args = parser.parse_args()
    HOST = args.report_as
    if args.state is None:
        args.state = DEFAULT_STATE if HOST == 'pandaharvester01' else '{}-{}'.format(DEFAULT_STATE, HOST)

    state = load_state(args.state)
    record = collect(state)
    if args.show:
        print(json.dumps(record, indent=2, sort_keys=True))
        return 0
    save_state(args.state, state)

    load_env(args.env)
    url = os.environ.get('SWF_MONITOR_URL')
    token = os.environ.get('SWF_REPORT_TOKEN')
    if not url or not token:
        print('SWF_MONITOR_URL and SWF_REPORT_TOKEN are required '
              '(environment or --env file)', file=sys.stderr)
        buffer_record(args.state, record)
        return 2

    # The backlog first, oldest first, so a reader sees the sequence.
    for path in buffered(args.state):
        try:
            with open(path) as handle:
                held = json.load(handle)
        except (OSError, ValueError):
            os.unlink(path)
            continue
        if post(held, url, token) is None:
            os.unlink(path)
        else:
            break

    failure = post(record, url, token)
    if failure:
        print('post failed, record buffered: {}'.format(failure), file=sys.stderr)
        buffer_record(args.state, record)
        return 1
    fetch = (record.get('fetching') or {}).get('queues') or {}
    print('reported: {} queue(s), {} fetch attempt(s), {} failed, {} worker(s) submitted'.format(
        len(fetch), sum(q['attempts'] for q in fetch.values()),
        sum(q['failed'] for q in fetch.values()),
        (record.get('submission') or {}).get('pushes_in_interval')))
    return 0


if __name__ == '__main__':
    sys.exit(main())
