"""One job's payload log, read from the cache of the Rucio log tarballs.

The one route by which this application reads a job's log files (swf-epicprod
docs/EPICPROD_OPS.md, Payload-log retrieval). ``scripts/cache-payload-log.py``
copies the job's log tarball from its Rucio replica and extracts its members
into ``$SWF_TMP_DIR/panda-logs/<jeditaskid>/<pandaid>/``. It needs the Rucio
proxy, so a page or a tool asks the prod-ops agent for it (``request_fetch``,
``ensure_cached``), and a program that the agent itself runs calls it directly
(``run_doer``).
"""
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

from django.conf import settings

logger = logging.getLogger(__name__)

DOER = Path(__file__).resolve().parents[2] / 'scripts' / 'cache-payload-log.py'
DOER_TIMEOUT_S = 300
# How long a tool waits for the agent. The usual fetch takes under a second.
ASK_WAIT_S = 20
# A failed fetch this recent is the answer; an older one is tried again.
ERROR_STANDS_S = 600


def job_dir(jeditaskid, pandaid):
    root = getattr(settings, 'SWF_TMP_DIR', '/data/swf-tmp')
    return os.path.join(root, 'panda-logs', str(jeditaskid), str(pandaid))


def is_cached(jeditaskid, pandaid):
    """The doer writes ``.done`` last, so it marks a complete copy. No single
    member does: a log may lack ``payload.stdout``."""
    return bool(jeditaskid and pandaid) and os.path.isfile(
        os.path.join(job_dir(jeditaskid, pandaid), '.done'))


def fetch_error(jeditaskid, pandaid):
    """The agent's record of a failed fetch ({attempts, last_error, ts}), or
    None."""
    try:
        with open(os.path.join(job_dir(jeditaskid, pandaid), '.error')) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def member_text(jeditaskid, pandaid, name):
    """The text of one cached log file, '' when the log has none of it."""
    if not is_cached(jeditaskid, pandaid):
        return ''
    path = os.path.join(job_dir(jeditaskid, pandaid), name)
    try:
        with open(path, errors='replace') as f:
            return f.read()
    except FileNotFoundError:
        return ''
    except OSError as exc:
        logger.warning('cached log %s unreadable: %s', path, exc)
        return ''


def request_fetch(scope, lfn, jeditaskid, pandaid, requested_by='', force=False,
                  log_bytes=None):
    """Ask the prod-ops agent to fetch the log. True when the message went.
    ``log_bytes`` is the log's size on the PanDA record: 0 for a job that wrote
    none, whose missing log is then no failure.

    The agent runs under the 'prodops' namespace and filters on it, so every
    caller must address it explicitly."""
    from .activemq_connection import ActiveMQConnectionManager
    msg = {'msg_type': 'fetch_payload_log', 'namespace': 'prodops',
           'scope': scope, 'lfn': lfn,
           'jeditaskid': str(jeditaskid), 'pandaid': str(pandaid),
           'requested_by': requested_by}
    if force:
        msg['force'] = True
    if log_bytes is not None:
        msg['log_bytes'] = int(log_bytes)
    try:
        return bool(ActiveMQConnectionManager().send_message(
            '/queue/epicprod.ops', json.dumps(msg)))
    except Exception as exc:                                  # noqa: BLE001
        logger.error('payload-log fetch request failed for job %s: %s', pandaid, exc)
        return False


def _error_age(jeditaskid, pandaid):
    try:
        return time.time() - os.path.getmtime(
            os.path.join(job_dir(jeditaskid, pandaid), '.error'))
    except OSError:
        return None


def ensure_cached(log_file, jeditaskid, pandaid, wait=ASK_WAIT_S):
    """(cached, reason): the job's log is in the cache, after asking the agent
    for it and waiting up to ``wait`` seconds where it was not. ``log_file`` is
    the job's log row on the PanDA record. ``wait=0`` asks and returns, for a
    caller that must answer at once."""
    if is_cached(jeditaskid, pandaid):
        return True, ''
    scope, lfn = (log_file or {}).get('scope'), (log_file or {}).get('lfn')
    if not (jeditaskid and scope and lfn):
        return False, 'no log file on the PanDA record'
    failed = fetch_error(jeditaskid, pandaid)
    if failed:
        age = _error_age(jeditaskid, pandaid)
        cap = getattr(settings, 'EPICPROD_MAX_FETCH_ATTEMPTS', 3)
        if failed.get('attempts', 0) >= cap or (age is not None and age < ERROR_STANDS_S):
            return False, failed.get('last_error') or 'the log fetch failed'
    asked = time.time()
    if not request_fetch(scope, lfn, jeditaskid, pandaid,
                         log_bytes=log_file.get('fsize')):
        return False, 'the ops agent could not be asked for the log'
    while time.time() - asked < wait:
        time.sleep(0.5)
        if is_cached(jeditaskid, pandaid):
            return True, ''
        age = _error_age(jeditaskid, pandaid)
        if age is not None and age <= time.time() - asked + 1:
            failed = fetch_error(jeditaskid, pandaid) or {}
            return False, failed.get('last_error') or 'the log fetch failed'
    return False, 'the log was requested from Rucio and is not here yet'


def run_doer(scope, lfn, jeditaskid, pandaid, timeout=DOER_TIMEOUT_S):
    """(directory, '') of the cached log after running the doer here, or
    (None, reason). For programs under the account that holds the Rucio proxy."""
    if is_cached(jeditaskid, pandaid):
        return job_dir(jeditaskid, pandaid), ''
    cmd = [sys.executable, str(DOER), '--scope', str(scope), '--lfn', str(lfn),
           '--jeditaskid', str(jeditaskid), '--pandaid', str(pandaid)]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f'log fetch timed out after {timeout}s'
    lines = (p.stderr or '').splitlines()
    for line in lines:
        logger.info('  cache-payload-log: %s', line[:200])
    if p.returncode != 0 or not is_cached(jeditaskid, pandaid):
        errors = [line for line in lines if line.startswith('ERROR')]
        return None, (errors[-1] if errors else f'doer exited {p.returncode}')[:300]
    return job_dir(jeditaskid, pandaid), ''
