#!/usr/bin/env python3
"""When in its slot an OSG pilot is removed: the removal profile.

A pilot takes an OSPool slot and runs PanDA jobs in it one after another.
The site, the pool or a lost connection can end the slot under a running
job. This reads every slot that ran a job in the window and gives, for each
age of the slot, the removals per 100 slot-hours lived at that age. A flat
rate is removal at random; a rate highest at the start is quick removal; a
peak at one age is a time limit. Counting removals alone would not tell
them apart, since far more slots reach their first half hour than their
fourth hour.

The slots are the PanDA jobs grouped by their batch id. A removed slot's
start, end and reason are read from its captured Condor event log
(monitor_app/batch_records.py); a slot whose connection was lost ends when
the connection did, not when the lease ran out. A pilot removed before it
ran any job is not counted: it lost no processing.

    cd /data/wenauseic/github/swf-monitor/src
    source ../../swf-testbed/.venv/bin/activate && source ~/.env
    python ../scripts/osg-removal-profile.py [--since 2026-10-27] [--json FILE]

Read-only.
"""
import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(THIS_DIR, '..', 'src'))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'swf_monitor_project.settings')

import django  # noqa: E402
django.setup()

from django.db import connections  # noqa: E402

from monitor_app import batch_records  # noqa: E402
from monitor_app.comp_snapshot import _uncut_site  # noqa: E402
from monitor_app.panda.constants import PANDA_SCHEMA  # noqa: E402

QUEUE = 'BNL_OSG_PanDA_1'
REMOVED = 8979                       # harvester: the batch job was removed
EDGES = [0, 10, 20, 30, 45, 60, 90, 120, 180, 240, 360, 480, 960]   # minutes
BURST_MINUTES, BURST_SIZE = 10, 5
REASONS = {'1013': 'slot shut down', '1005': 'interrupted, no reason given', '1008': 'connection lost'}

SLOTS = f'''
    SELECT batchid, MAX(destinationsite), MIN(starttime), MAX(endtime),
           MAX(pandaid) FILTER (WHERE superrorcode = {REMOVED}), COUNT(*),
           SUM(EXTRACT(EPOCH FROM endtime - starttime)) FILTER (WHERE superrorcode = {REMOVED}),
           SUM(EXTRACT(EPOCH FROM endtime - starttime))
    FROM (SELECT batchid, destinationsite, starttime, endtime, pandaid, superrorcode, computingsite, jobstatus
            FROM "{PANDA_SCHEMA}"."jobsactive4"
          UNION ALL
          SELECT batchid, destinationsite, starttime, endtime, pandaid, superrorcode, computingsite, jobstatus
            FROM "{PANDA_SCHEMA}"."jobsarchived4") j
    WHERE computingsite = %s AND jobstatus IN ('finished', 'failed') AND starttime >= %s
      AND endtime > starttime AND COALESCE(batchid, '') <> ''
    GROUP BY batchid'''


def captured_logs():
    """{pandaid: path} of every captured event log, from one listing of the
    store; looking each job up by itself scans every day's directory."""
    root, found = batch_records.store_root(), {}
    for day in sorted(d for d in os.listdir(root) if d[:2].isdigit()):
        for name in os.listdir(os.path.join(root, day)):
            stem, ext = os.path.splitext(name)
            if ext == '.log':
                found[stem] = os.path.join(root, day, name)
    return found


def event_log(path):
    """(start, end, reason) of a removed slot from its Condor event log, in
    the log's own clock, or None without a log or a readable eviction. The
    logs captured from 2026-10-27 to 10-31 were stored compressed and cannot
    be read."""
    if not path:
        return None
    with open(path, encoding='utf-8', errors='replace') as f:
        text = f.read()
    events = re.findall(r'(?ms)^(\d{3}) \([^)]*\) (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) ([^\n]*)\n(.*?)^\.\.\.', text)
    at = lambda t: datetime.strptime(t, '%Y-%m-%d %H:%M:%S')  # noqa: E731
    start = [at(t) for c, t, _h, _b in events if c == '001']
    evicted = [(at(t), h + b) for c, t, h, b in events if c == '004']
    if not start or not evicted:
        return None
    end, said = evicted[-1]
    code = re.search(r'Code (\d+)', said)
    code = code.group(1) if code else ''
    if code == '1008':
        lost = [at(t) for c, t, _h, _b in events if c == '022' and start[-1] <= at(t) <= end]
        end = lost[-1] if lost else end
    return start[-1], end, REASONS.get(code, 'other')


def profile(slots):
    """Per age bin: slot-hours lived, removals, removals per 100 slot-hours."""
    lived, removed = [0.0] * (len(EDGES) - 1), [0] * (len(EDGES) - 1)
    for minutes, gone in slots:
        for i, (a, b) in enumerate(zip(EDGES, EDGES[1:])):
            if minutes > a:
                lived[i] += (min(minutes, b) - a) / 60
            if gone and a <= minutes < b:
                removed[i] += 1
    return [{'from': a, 'to': b, 'slot_hours': round(h), 'removed': n,
             'per_100h': round(100 * n / h, 2) if h >= 20 else None}
            for a, b, h, n in zip(EDGES, EDGES[1:], lived, removed)]


def bursts(times):
    """How many of the removals came with at least BURST_SIZE at the same
    site within BURST_MINUTES."""
    times, n = sorted(times), 0
    for t in times:
        near = sum(1 for u in times if abs((u - t).total_seconds()) <= BURST_MINUTES * 60 / 2)
        n += near >= BURST_SIZE
    return n


def main():
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('--since', default='2026-10-27',
                   help='slots started from this date; removals are recorded since 2026-10-26')
    p.add_argument('--sites', type=int, default=10, help='sites shown, most removals first')
    p.add_argument('--json', help='write the whole result here')
    args = p.parse_args()

    with connections['panda'].cursor() as cur:
        cur.execute("SET default_transaction_read_only = on")
        cur.execute("SET statement_timeout = '60s'")
        cur.execute(SLOTS, [QUEUE, args.since])
        rows = cur.fetchall()

    everywhere, by_site, by_reason, when = [], defaultdict(list), defaultdict(list), defaultdict(list)
    hours, logs, no_log = Counter(), captured_logs(), 0
    for _batch, site, start, end, pandaid, jobs, lost_s, job_s in rows:
        site = _uncut_site(site) or 'not reported'
        minutes, reason = (end - start).total_seconds() / 60, None
        hours['jobs'] += jobs
        hours['processing'] += float(job_s or 0) / 3600
        if pandaid:
            hours['lost'] += float(lost_s or 0) / 3600
            record = event_log(logs.get(str(pandaid)))
            if record:
                minutes, reason = (record[1] - record[0]).total_seconds() / 60, record[2]
                when[site].append(record[1])
            else:
                no_log, reason = no_log + 1, 'no readable log'
                when[site].append(end - timedelta(hours=5))
        slot = (minutes, bool(pandaid))
        everywhere.append(slot)
        by_site[site].append(slot)
        for name in set(REASONS.values()):
            by_reason[name].append((minutes, reason == name))
    result = {'since': args.since, 'slots': len(rows), 'removed': sum(g for _m, g in everywhere),
              'without_log': no_log, 'hours': {k: round(v) for k, v in hours.items()},
              'all': profile(everywhere), 'reasons': {k: profile(v) for k, v in by_reason.items()}, 'sites': {}}
    order = sorted(by_site, key=lambda s: -sum(g for _m, g in by_site[s]))
    for site in order:
        n = sum(g for _m, g in by_site[site])
        if not n:
            continue
        ages = sorted(m for m, g in by_site[site] if g)
        result['sites'][site] = {
            'slots': len(by_site[site]), 'removed': n, 'in_bursts': bursts(when[site]),
            'days': len({t.date() for t in when[site]}),
            'median_age_min': round(ages[len(ages) // 2]), 'profile': profile(by_site[site])}
    if args.json:
        with open(args.json, 'w') as f:
            json.dump(result, f, indent=1)

    bins = [f"{b['from']}-{b['to']}" for b in result['all']]
    print(f"Slots since {args.since}: {result['slots']:,}; removed under a job: {result['removed']:,} "
          f"({no_log} timed by PanDA, without a readable log). Processing {result['hours']['processing']:,} h, "
          f"lost to removals {result['hours']['lost']:,} h.")
    print('\nRemovals per 100 slot-hours, by slot age in minutes')
    print(f"{'':32}" + ''.join(f'{b:>9}' for b in bins))
    lines = [('all', result['all'])] + list(result['reasons'].items()) + \
        [(s, result['sites'][s]['profile']) for s in list(result['sites'])[:args.sites]]
    for name, prof in lines:
        print(f'{name[:31]:32}' + ''.join(f"{'-' if b['per_100h'] is None else b['per_100h']:>9}" for b in prof))
    print(f"{'slot-hours, all':32}" + ''.join(f"{b['slot_hours']:>9,}" for b in result['all']))
    print(f"{'removals, all':32}" + ''.join(f"{b['removed']:>9,}" for b in result['all']))
    print('\nsite: slots, removed, of them in bursts, days, median age (min)')
    for s in list(result['sites'])[:args.sites]:
        r = result['sites'][s]
        print(f"{s[:31]:32}{r['slots']:>9,}{r['removed']:>8,}{r['in_bursts']:>8,}{r['days']:>6}{r['median_age_min']:>7}")


if __name__ == '__main__':
    main()
