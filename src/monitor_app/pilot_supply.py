"""Whether enough pilots that can start are waiting at a queue.

Harvester keeps a fixed number of pilots waiting at the OSG pool (600), or
as many as there are activated jobs when those are fewer. A waiting pilot
that cannot start, because no image was assigned to it or because it has
already started once, still counts towards that number, and so does one
that Harvester's own records hold after it has ended. The submit host
therefore reports the pilots that can start (docs/OSG_SUBMIT_REPORTER.md),
and this module judges them against the number due.

One judgment for every reader: the room's pilot supply line
(docs/COMP_SNAPSHOT.md) and the pilot_supply alarm (docs/alarms.md).
"""
import logging
from datetime import datetime, timedelta, timezone as dt_timezone

from django.db import connections
from django.utils import timezone

logger = logging.getLogger(__name__)

# The pilots are short when every reading of this many minutes is under
# half of those due: a burst of starts is refilled within a few minutes.
SHORT_MINUTES = 10
# A job calls for a pilot once it has been activated this long. Harvester
# takes a few minutes to answer new work, which is not a shortage.
ACTIVATED_MINUTES = 15
# With fewer pilots due than this, a handful starting together is already
# half of them; a queue whose jobs never start is the queue_stalled alarm's.
MIN_DUE = 100
# Without a reading for this long the count is not known.
READING_STALE_MINUTES = 15


def activated_jobs(minutes=ACTIVATED_MINUTES):
    """{queue: jobs activated for ``minutes`` or longer and not yet taken}."""
    from monitor_app.panda.constants import PANDA_SCHEMA
    with connections['panda'].cursor() as cursor:
        cursor.execute(f'''
            SELECT computingsite, COUNT(*) FROM "{PANDA_SCHEMA}"."jobsactive4"
            WHERE jobstatus = 'activated'
              AND statechangetime < (now() AT TIME ZONE 'UTC') - make_interval(mins => %s)
            GROUP BY 1''', [int(minutes)])
        return {queue: int(n) for queue, n in cursor.fetchall()}


def _at(value):
    at = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    return at if at.tzinfo else at.replace(tzinfo=dt_timezone.utc)


def judge(pilots, activated, now=None):
    """One queue's supply of pilots that can start, or None for a queue whose
    host does not report them.

    ``pilots`` is the queue's reading in the comp snapshot (``limit``,
    ``max_workers``, ``running``, ``startable_recent``), ``activated`` the
    jobs that call for a pilot. Returns ``{startable, due, short, since,
    read_at, unknown}``: ``since`` is the first of the unbroken readings
    under half of those due, ``unknown`` the reason when the count cannot be
    judged, else None."""
    readings = (pilots or {}).get('startable_recent')
    if readings is None:
        return None
    now = now or timezone.now()
    out = {'startable': None, 'due': None, 'short': False, 'since': None,
           'read_at': None, 'unknown': None}
    if not readings:
        out['unknown'] = 'no count of the waiting pilots in the last hour'
        return out
    readings = [(_at(at), int(n)) for at, n in readings]
    read_at, out['startable'] = readings[-1]
    out['read_at'] = read_at.isoformat()
    if now - read_at > timedelta(minutes=READING_STALE_MINUTES):
        out['unknown'] = 'the waiting pilots are no longer counted'
        return out
    if pilots.get('limit') is None:
        out['unknown'] = 'the limit Harvester applies is not reported'
        return out
    due = min(int(activated or 0), int(pilots['limit']))
    try:
        # Harvester starts no pilot past its maxWorkers
        due = min(due, max(int(pilots.get('max_workers')) - int(pilots.get('running') or 0), 0))
    except (TypeError, ValueError):
        pass
    out['due'] = due
    if due < MIN_DUE:
        return out
    since = None
    for at, n in reversed(readings):
        if 2 * n >= due:
            break
        since = at
    if since is not None:
        out['since'] = since.isoformat()
        out['short'] = read_at - since >= timedelta(minutes=SHORT_MINUTES)
    return out


def startable_supply():
    """Every queue whose host reports its startable pilots, judged now, with
    the jobs that call for one. Read by the pilot_supply alarm."""
    from monitor_app.comp_snapshot import _Build
    try:
        pilots, activated = _Build().pilots(), activated_jobs()
    except Exception as exc:  # noqa: BLE001
        logger.exception('startable_supply failed')
        return {'error': f'{type(exc).__name__}: {exc}'}
    queues = []
    for queue, p in sorted(pilots.items()):
        verdict = judge(p, activated.get(queue, 0))
        if verdict is not None:
            queues.append({'queue': queue, 'activated': activated.get(queue, 0),
                           'waiting': p.get('waiting_schedd'), 'running': p.get('running'),
                           'limit': p.get('limit'), **verdict})
    return {'short_minutes': SHORT_MINUTES, 'activated_minutes': ACTIVATED_MINUTES,
            'queues': queues}
