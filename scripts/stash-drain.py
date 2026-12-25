#!/usr/bin/env python3
"""stash-drain.py — register stashed outputs where they lie.

The registrar of the failover stash (swf-epicprod
docs/RUCIO_FAILOVER_STASH.md). A job whose output JLab would not take
writes it to the BNL science-data RSE, BNL-XRD, at the path Rucio's
deterministic naming gives its logical name, and records what it
stashed. The file is therefore already home; what the catalog of record
is owed is the replica row. This pass supplies it when JLab answers.

One pass:

1. Read what the jobs stashed, from the payload reports — the PanDA
   metatable for a finished job, the swept copy for a failed one.
2. Confirm each file at the door, with its size and checksum.
3. Probe JLab. If it does not answer, the pass ends without touching
   anything: a stash that cannot be registered is a backlog, which is
   the point of having one.
4. Register each file in the JLab catalog by logical name at the stash
   RSE, with its event count, through the registrar's own registration;
   verify the replica reads AVAILABLE. Nothing is copied and nothing is
   removed: the file stays where it is, a replica like any other, and a
   later move is Rucio's to make.

Retries live here and nowhere else. A file that will not register keeps
its entry and is tried again on later passes, once an hour and a bounded
number of times, with its reason kept in the drain's state file.

Django-bootstrap standalone script — also usable by hand::

    cd /data/wenauseic/github/swf-monitor/src
    ../../swf-testbed/.venv/bin/python ../scripts/stash-drain.py \
        [--hours 168] [--limit N] [--entry /TEST/stash-probe/x.txt] [--dry-run]
        [--supersede <owed name> <delivered name>]

``--entry`` names a logical file already at its deterministic path on the
stash RSE and registers it as a stash entry would be: the hand test of
the path, and the way to register a stashed file no report names.

``--supersede`` settles an entry whose row a later attempt delivered under
another logical name, typically a ``.tryN`` rerun, when the owed name can
no longer be registered (a catalog row of another size holds it). The
delivered name must read AVAILABLE in the JLab catalog; the entry is then
marked superseded, is never tried again, and leaves the given-up list.

The last stdout line is a JSON summary; progress goes to stderr.
Exit codes: 0 ok · 5 no usable credential.
"""
import argparse
import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone as dt_timezone

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(THIS_DIR, '..', 'src'))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'swf_monitor_project.settings')

import django  # noqa: E402
django.setup()

from django.db import connections  # noqa: E402

from monitor_app.models import EpicProdJob  # noqa: E402
from monitor_app.panda.constants import PANDA_SCHEMA  # noqa: E402

# The stash: the BNL science-data RSE of the JLab catalog, its write door,
# and its deterministic prefix, so a stashed file sits at the PFN its
# logical name resolves to. The same values run.sh writes with
# (STASH_DOOR, STASH_PREFIX).
STASH_RSE = os.environ.get('STASH_RSE', 'BNL-XRD')
STASH_DOOR = os.environ.get('STASH_DOOR', 'root://epicxrd1.sdcc.bnl.gov:1094')
STASH_PREFIX = os.environ.get('STASH_PREFIX', '/eic/EPIC')
DEFAULT_HOURS = 168
STATE_PATH = os.environ.get('STASH_DRAIN_STATE',
                            '/data/wenauseic/swf-delivery/stash-drain-state.json')
RETRY_INTERVAL_S = int(os.environ.get('STASH_RETRY_INTERVAL_S', 3600))
MAX_ATTEMPTS = int(os.environ.get('STASH_MAX_ATTEMPTS', 8))
# A test output (under /TEST/) registered from the stash removes itself, as
# the payload canaries' do.
TEST_LIFETIME_S = 7 * 86400

# The JLab catalog's registrar: its identity, client, deterministic path and
# one registration by logical name. Imported rather than copied, so the two
# writers into the catalog of record cannot drift.
_spec = importlib.util.spec_from_file_location(
    'registrar', os.path.join(THIS_DIR, 'registrar.py'))
_reg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_reg)
JLAB_SCOPE = _reg.RUCIO_SCOPE


def _log(msg):
    print(msg, file=sys.stderr, flush=True)


def stash_path(owes):
    """The path at the stash door of a logical name: the RSE's deterministic
    prefix and the name."""
    return '/' + '/'.join(p for p in f'{STASH_PREFIX}/{owes}'.split('/') if p)


def stashed_entries(since, limit=None):
    """What jobs said they stashed: [(pandaid, entry, report)] from the
    reports."""
    found, seen = [], set()
    sql = f"""
        SELECT m."pandaid", m."metadata"
        FROM "{PANDA_SCHEMA}"."metatable" m
        JOIN "{PANDA_SCHEMA}"."jobsarchived4" j ON j."pandaid" = m."pandaid"
        WHERE j."modificationtime" >= %s AND j."processingtype" IN ('epicproduction', 'canary')
          AND m."metadata" ~ %s
    """
    # Canaries included: their /TEST/ outputs stash and drain like
    # production's, and a canary is how the failover chain is proven
    # (swf-epicprod docs/RUCIO_FAILOVER_STASH.md, Sequencing).
    # Only reports whose stash list is non-empty leave the database. Every
    # report carries a "stash" key, mostly an empty list; reading them all
    # brought 633,400 reports (6.8 GB) into this process for 1,375 that
    # stashed anything, and the pass held 13.7 GB every half hour
    # (2026-10-30).
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(sql, [since, r'"stash"\s*:\s*\[\s*\{'])
            for pandaid, raw in cursor.fetchall():
                try:
                    metadata = json.loads(raw) if isinstance(raw, str) else raw
                except (ValueError, TypeError):
                    continue
                report = (metadata or {}).get('payload') or {}
                for entry in report.get('stash') or []:
                    seen.add(int(pandaid))
                    found.append((int(pandaid), entry, report))
    except Exception as e:                                    # noqa: BLE001
        _log(f'ERROR: metatable read failed: {e}')

    try:
        for job in (EpicProdJob.objects.filter(
                        updated_at__gte=since,
                        data__payload_report__report__stash__contains=[{}])
                    .only('pandaid', 'data').iterator()):
            if int(job.pandaid) in seen:
                continue
            report = ((job.data or {}).get('payload_report') or {}).get('report') or {}
            for entry in report.get('stash') or []:
                found.append((int(job.pandaid), entry, report))
    except Exception as e:                                    # noqa: BLE001
        _log(f'ERROR: filed reports unreadable: {e}')
    return found[:limit] if limit else found


def hand_entry(owes):
    """A stash entry for a logical name given by hand: the file is expected
    at its deterministic path on the stash RSE."""
    owes = '/' + owes.lstrip('/')
    return (0, {'stashed_as': owes, 'path': stash_path(owes), 'owes': owes,
                'reason': 'registered by hand from the stash', 'by_hand': True}, None)


def stored_at(door, path):
    """(bytes, adler32) of a file at a door, or None when it is not there.
    A storage token where the door takes one, else no credential."""
    from swf_epicprod.jlab_auth import door_access
    door, env, _how = door_access(door, path)
    try:
        stat = subprocess.run(['xrdfs', door, 'stat', path],
                              capture_output=True, text=True, timeout=120, env=env)
        if stat.returncode != 0:
            return None
        size = None
        for line in (stat.stdout or '').splitlines():
            if line.strip().startswith('Size:'):
                size = int(line.split(':', 1)[1].strip())
        check = subprocess.run(['xrdfs', door, 'query', 'checksum', path],
                               capture_output=True, text=True, timeout=300, env=env)
        adler = ''
        if check.returncode == 0:
            parts = (check.stdout or '').split()
            if len(parts) >= 2 and parts[0].startswith('adler32'):
                adler = parts[1]
        return (size, adler) if size is not None and adler else None
    except Exception as e:                                    # noqa: BLE001
        _log(f'WARNING: storage probe failed for {path}: {e}')
        return None


def load_state():
    """The drain's own record of every entry it has tried to register:
    attempts, last attempt, outcome, reason. A file beside the storage
    store, no table."""
    try:
        with open(STATE_PATH) as handle:
            state = json.load(handle) or {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        _log(f'WARNING: the drain state at {STATE_PATH} is unreadable: {e}')
        return {}
    # Before the drain settled an absent file as missing at first sight it
    # recorded the registrar's 'undelivered' answer as a failure and tried
    # it to the ceiling (3,631 entries, 2026-09-19 to 10-08). Those entries
    # are missing, not given up.
    for entry_state in state.values():
        if (entry_state.get('outcome') == 'failed'
                and (entry_state.get('reason') or '').startswith('registration undelivered')):
            entry_state['outcome'] = 'missing'
            entry_state.setdefault('missing_at', entry_state.get('last_attempt', ''))
    return state


def is_test(owes):
    """Whether an output is a canary's or a trial's. One that will not
    register is logged and counted apart (``tests_unregistered``): it is not
    production, so it neither marks the pass partial nor raises the alarm."""
    return str(owes).startswith('/TEST/')


def given_up(state):
    """The production entries the drain no longer tries by itself: every
    attempt used and not settled, whatever the last outcome (a retry by
    hand that met no answer leaves ``deferred``). Only a person brings one home (``--entry``); the
    alarm stash_given_up fires while any is listed here."""
    return [name for name, entry_state in state.items()
            if entry_state.get('outcome') not in SETTLED
            and not is_test(entry_state.get('owes') or name)
            and int(entry_state.get('attempts') or 0) >= MAX_ATTEMPTS]


def report(summary, state):
    """Print the pass summary, with the count of entries given up from the
    whole record, on every exit."""
    summary['given_up'] = len(given_up(state))
    print(json.dumps(summary))


def save_state(state):
    try:
        tmp = STATE_PATH + '.tmp'
        with open(tmp, 'w') as handle:
            json.dump(state, handle, indent=1, sort_keys=True)
        os.replace(tmp, STATE_PATH)
    except OSError as e:
        _log(f'ERROR: the drain state was not written to {STATE_PATH}: {e}')


# An entry the drain is done with: delivered, absent at the stash, or
# delivered under another name.
SETTLED = ('home', 'missing', 'superseded')


def due(entry_state, by_hand=False):
    """Whether this entry is due an attempt now: never after it is home,
    once an hour otherwise, and a bounded number of times unless an
    operator names it by hand."""
    if entry_state.get('outcome') in SETTLED:
        return False
    if not by_hand and int(entry_state.get('attempts') or 0) >= MAX_ATTEMPTS:
        return False
    last = entry_state.get('last_attempt')
    if not last:
        return True
    try:
        when = datetime.fromisoformat(last)
    except ValueError:
        return True
    return (datetime.now(dt_timezone.utc) - when).total_seconds() >= RETRY_INTERVAL_S


def supersede(state, owed, delivered, jlab):
    """Settle the entry owing ``owed`` as delivered under ``delivered``.

    Returns '' when the entry is marked superseded, or the reason it was
    not. The delivered name must hold an AVAILABLE replica in the JLab
    catalog, so the mark cannot hide an output that was never delivered.
    """
    owed = '/' + owed.lstrip('/')
    delivered = '/' + delivered.lstrip('/')
    name = next((n for n, s in state.items()
                 if n == owed or s.get('owes') == owed), None)
    if name is None:
        return f'no drain entry owes {owed}'
    if state[name].get('outcome') in ('home', 'superseded'):
        return f"{owed} is already {state[name]['outcome']}"
    try:
        replicas = list(jlab.list_replicas(
            [{'scope': JLAB_SCOPE, 'name': delivered}], all_states=True))
    except Exception as e:                                    # noqa: BLE001
        return f'the JLab catalog did not answer for {delivered}: {e}'
    available = sorted(rse for r in replicas
                       for rse, st in (r.get('states') or {}).items() if st == 'AVAILABLE')
    if not available:
        return f'{delivered} has no AVAILABLE replica in the JLab catalog'
    now = datetime.now(dt_timezone.utc).isoformat()
    state[name].update({
        'outcome': 'superseded',
        'superseded_at': now,
        'delivered_as': delivered,
        'reason': f"superseded: the row was delivered as {delivered} "
                  f"(AVAILABLE at {', '.join(available)})",
    })
    return ''


def register_in_place(entry, events, jlab, rse):
    """One stashed file registered by logical name at the RSE it lies on,
    the registrar's way, and verified AVAILABLE. Returns ('home', ''),
    ('missing', reason) when the storage answers that the file is not
    there, ('deferred', reason) when the storage or the catalog gave no
    answer either way, or ('failed', reason)."""
    owes = entry['owes']
    # The registrar's completion reads the replica back and answers
    # 'registered' only when it reads AVAILABLE at the RSE.
    outcome, reason = _reg.complete(jlab, rse, owes, events)
    if outcome == 'undelivered':
        # Settled at first sight: a file the storage says is absent does
        # not arrive later, and retrying it only repeats the report.
        return 'missing', reason
    if outcome == 'deferred':
        # No answer is not a failure of the file: it is tried again at the
        # next interval without using up one of its attempts. On 2026-12-05
        # BNL-XRD's checksum queries failed for a day and used up all eight
        # attempts of 2,979 outputs that were safe at the door.
        return 'deferred', reason
    if outcome != 'registered':
        return 'failed', f'registration {outcome}: {reason}'
    if owes.startswith('/TEST/'):
        try:
            jlab.set_metadata(JLAB_SCOPE, owes, 'lifetime', TEST_LIFETIME_S)
        except Exception as e:                                # noqa: BLE001
            _log(f'WARNING: lifetime not set on the test output {owes}: {e}')
    return 'home', ''


def register_all(entries, state, rse, summary, dry_run=False):
    """Every due entry registered where it lies, a few at a time, inside
    a pass budget, with the state saved as it goes.

    The registrar's completion (``_reg.complete``) confirms the file at
    the door itself (stat and checksum), so nothing is confirmed twice.
    Workers each hold their own catalog client; the state is written
    after every outcome under a lock, so a pass cut short by the agent's
    timeout keeps everything it registered (a pass that saved only at
    its end lost its work to the timeout, 2026-09-18). What the budget
    leaves waits for the next hourly pass, which skips what went home."""
    import threading
    import time as _time
    from concurrent.futures import ThreadPoolExecutor

    evgen = _reg._evgen
    workers = max(1, int(os.environ.get('STASH_WORKERS', 8)))
    budget_s = float(os.environ.get('STASH_PASS_BUDGET_S', 1500))
    started = _time.monotonic()
    now = datetime.now(dt_timezone.utc).isoformat()
    lock = threading.Lock()
    local = threading.local()

    work = []
    for pandaid, entry, report in entries:
        name = entry['stashed_as']
        entry_state = state.setdefault(name, {})
        if not due(entry_state, by_hand=entry.get('by_hand', False)):
            if entry_state.get('outcome') != 'home':
                summary['deferred'].append({'stashed_as': name, 'owes': entry['owes'],
                                            'reason': entry_state.get('reason', '')})
            continue
        events = entry.get('events')
        if events is None and report is not None:
            events = _reg._events_for(report, entry.get('owes', ''))
        work.append((pandaid, entry, events))
    summary['due'] = len(work)
    if dry_run:
        summary['home'].extend(e['owes'] for _p, e, _ev in work)
        return

    def client():
        if not hasattr(local, 'jlab'):
            local.jlab = evgen.rucio_client()
        return local.jlab

    saved = [0]

    def one(item):
        pandaid, entry, events = item
        name = entry['stashed_as']
        if _time.monotonic() - started > budget_s:
            return name, 'budget', ''
        try:
            outcome, reason = register_in_place(entry, events, client(), rse)
        except Exception as e:                                # noqa: BLE001
            outcome, reason = 'failed', f'{type(e).__name__}: {e}'
        with lock:
            entry_state = state.setdefault(name, {})
            if outcome != 'deferred':
                entry_state['attempts'] = int(entry_state.get('attempts') or 0) + 1
            entry_state['last_attempt'] = now
            entry_state['outcome'] = outcome
            entry_state['reason'] = reason
            entry_state['owes'] = entry['owes']
            if outcome == 'home':
                entry_state['home_at'] = now
                summary['moved'] += 1
                summary['home'].append(entry['owes'])
            elif is_test(entry['owes']):
                summary['tests_unregistered'] += 1
                if outcome == 'missing':
                    entry_state['missing_at'] = now
            elif outcome == 'deferred':
                summary['deferred'].append({'stashed_as': name, 'owes': entry['owes'],
                                            'reason': reason})
                summary['unanswered'] += 1
                summary.setdefault('unanswered_reason', reason)
            else:
                summary['failed'].append(f'{name}: {reason}')
                if outcome == 'missing':
                    entry_state['missing_at'] = now
                    summary['missing_at_stash'] += 1
            saved[0] += 1
            if saved[0] % 20 == 0:
                save_state(state)
        _log(f"{pandaid} {name} at {rse}: {outcome}{' — ' + reason if reason else ''}")
        return name, outcome, reason

    left = 0
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for name, outcome, _reason in pool.map(one, work):
                if outcome == 'budget':
                    left += 1
    finally:
        save_state(state)
    if left:
        summary['deferred'].append({'stashed_as': f'{left} entries', 'owes': '',
                                    'reason': f'pass budget of {budget_s:.0f}s reached before they were tried'})
        _log(f'pass budget reached: {left} due entries wait for the next pass')


def jlab_reachable():
    """Whether the catalog of record is answering at all."""
    try:
        from pcs.services import _jlab_rucio_auth
        return bool(_jlab_rucio_auth(timeout=20))
    except Exception as e:                                    # noqa: BLE001
        _log(f'JLab probe failed: {e}')
        return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--hours', type=float, default=DEFAULT_HOURS)
    parser.add_argument('--limit', type=int, default=None)
    parser.add_argument('--rse', default=STASH_RSE,
                        help='the stash RSE, where the files lie and are registered')
    parser.add_argument('--entry', action='append', default=[],
                        help='a logical name already at its deterministic path '
                             'on the stash RSE, registered as a stash entry')
    parser.add_argument('--dry-run', action='store_true',
                        help='read and probe; register nothing')
    parser.add_argument('--supersede', nargs=2, action='append', default=[],
                        metavar=('OWED', 'DELIVERED_AS'),
                        help='settle the entry owing OWED as delivered under '
                             'DELIVERED_AS, which must read AVAILABLE in JLab')
    args = parser.parse_args()

    since = datetime.now(dt_timezone.utc) - timedelta(hours=args.hours)
    summary = {'entries': 0, 'catalogued': 0, 'missing_at_stash': 0,
               'jlab_reachable': None, 'rse': args.rse, 'moved': 0, 'home': [],
               'deferred': [], 'failed': [], 'unanswered': 0, 'tests_unregistered': 0,
               'dry_run': bool(args.dry_run)}
    state = load_state()

    entries = list(stashed_entries(since, limit=args.limit))
    # A name given by hand is tried past the attempt ceiling. A report that
    # carries it supplies the entry, so the registration keeps its event
    # count; a name no report carries is a bare entry at its path.
    named = {'/' + owes.lstrip('/') for owes in args.entry}
    for _pandaid, entry, _report in entries:
        if entry.get('owes') in named:
            entry['by_hand'] = True
    reported = {entry.get('owes') for _pandaid, entry, _report in entries}
    entries += [hand_entry(owes) for owes in sorted(named - reported)]
    summary['entries'] = len(entries)

    evgen = _reg._evgen
    # The catalog takes a token from the PanDA server, the stash door a
    # storage token (swf_epicprod.jlab_auth).
    try:
        evgen.rucio_client()
    except evgen.DoerError as e:
        summary['failed'].append(f'no usable credential: {e}')
        if not args.dry_run:
            store_state(summary, entries, state)
        report(summary, state)
        return 5

    # Entries settled by hand as delivered under another name, before the
    # pass, so the record the pass stores no longer lists them as given up.
    if args.supersede:
        summary['superseded'] = []
        jlab = evgen.rucio_client()
        for owed, delivered in args.supersede:
            refused = supersede(state, owed, delivered, jlab)
            if refused:
                summary['failed'].append(f'supersede {owed}: {refused}')
                _log(f'not superseded: {refused}')
            else:
                summary['superseded'].append(owed)
                _log(f'superseded: {owed} delivered as {delivered}')
        if not args.dry_run:
            save_state(state)

    if not entries:
        # An empty stash is the good state and still worth recording: the
        # page must be able to say "nothing is waiting, as of this pass"
        # rather than "the drain has never run".
        summary['jlab_reachable'] = jlab_reachable()
        if not args.dry_run:
            store_state(summary, [], state)
        report(summary, state)
        return 0

    # The catalog of record is asked first, before any file is confirmed
    # at the door: a silent catalog ends the pass in seconds with the
    # entries kept, the page current, and nothing touched. Confirming
    # every stashed file first cost 30 minutes on 871 entries and no
    # pass completed for 14 hours (2026-09-17).
    summary['jlab_reachable'] = jlab_reachable()
    if not summary['jlab_reachable']:
        _log('JLab is not answering; the stash keeps its entries for a later pass')
        if not args.dry_run:
            store_state(summary, entries, state)
        report(summary, state)
        return 0

    register_all(entries, state, args.rse, summary, dry_run=args.dry_run)

    if not args.dry_run:
        save_state(state)
        store_state(summary, entries, state)
    # The pass summary names what it did; tens of thousands of names
    # belong in the state file, not on one log line.
    for key in ('home', 'failed', 'deferred'):
        summary[f'{key}_count'] = len(summary[key])
        summary[key] = summary[key][:50]
    report(summary, state)
    return 0


def store_state(summary, entries, state):
    """Keep the pass and what is stashed where a page can read it.

    The page shows what the stash holds, what it owes, and how far each
    entry got; reading the catalog to render that would be a remote call
    in a render, so the drain leaves its own account behind instead.
    """
    from monitor_app.cached_product import get_product
    rows = []
    for pandaid, entry, _report in entries:
        name = entry.get('stashed_as', '')
        entry_state = state.get(name) or {}
        rows.append({
            'pandaid': pandaid,
            'stashed_as': name,
            'path': entry.get('path', ''),
            'owes': entry.get('owes', ''),
            'reason': entry.get('reason', ''),
            'outcome': entry_state.get('outcome', ''),
            'attempts': int(entry_state.get('attempts') or 0),
            'last_attempt': entry_state.get('last_attempt', ''),
            'last_error': entry_state.get('reason', '') if entry_state.get('outcome') != 'home' else '',
        })
    payload = {
        'built_at': datetime.now(dt_timezone.utc).isoformat(),
        'rse': STASH_RSE,
        'door': STASH_DOOR,
        'destination_rse': summary.get('rse', STASH_RSE),
        'jlab_reachable': summary.get('jlab_reachable'),
        'entries': rows,
        'catalogued': summary.get('catalogued', 0),
        'missing_at_stash': summary.get('missing_at_stash', 0),
        'moved': summary.get('moved', 0),
        'home': summary.get('home', []),
        'deferred': len(summary.get('deferred', [])),
        'failed': summary.get('failed', []),
        # From the whole record, not the report window: an entry given up
        # stays listed after its job leaves the window, until it is home.
        'max_attempts': MAX_ATTEMPTS,
        'given_up': [{'stashed_as': name,
                      'owes': state[name].get('owes', ''),
                      'attempts': int(state[name].get('attempts') or 0),
                      'last_attempt': state[name].get('last_attempt', ''),
                      'reason': (state[name].get('reason') or '')[:300]}
                     for name in given_up(state)],
    }
    try:
        get_product('stash_state', lambda: payload,
                    ttl_seconds=24 * 3600, refresh=True)
    except Exception as e:                                    # noqa: BLE001
        _log(f'WARNING: the stash state was not stored: {e}')


if __name__ == '__main__':
    sys.exit(main())
