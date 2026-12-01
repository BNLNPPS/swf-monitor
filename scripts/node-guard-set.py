#!/usr/bin/env python3
"""Record a person's decision on one node of the node guard's record.

The same decision the Node guard page's form makes (viewdir/panda_node_guard.py,
panda_node_guard_set): clear, pin, unpin (back to clear; the guard may trip it
again) or open a black hole by hand, through the record's set_status, recorded
as one node_guard_set action. For a session carrying an operator's decision,
where the page's form is refused on the external face. The guard:
site-canary docs/NODE_GUARD.md, The record.

By hand, from swf-monitor/src:
    ../../swf-testbed/.venv/bin/python ../scripts/node-guard-set.py \\
        BNL_OSG_PanDA_1 fc30415 clear --by wenaus --note "..." [--dry-run]
"""
import argparse
import json
import logging
import os
import sys

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(THIS_DIR, '..', 'src'))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'swf_monitor_project.settings')

import django  # noqa: E402
django.setup()

from canary.store import nodes as node_record  # noqa: E402
from canary.store.models import NodeState  # noqa: E402
from monitor_app.epicprod_logging import log_epicprod_action  # noqa: E402

logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                    format='%(levelname)s node-guard-set %(message)s')
log = logging.getLogger(__name__)

STATUS = {'clear': 'clear', 'unpin': 'clear', 'pin': 'pinned', 'open': 'black_hole'}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('queue')
    ap.add_argument('host')
    ap.add_argument('action', choices=sorted(STATUS))
    ap.add_argument('--by', required=True, help='the person whose decision this is')
    ap.add_argument('--note', default='', help='why, as the page form takes it')
    ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args()

    before = NodeState.objects.filter(queue__name=a.queue, host=a.host).first()
    summary = {'queue': a.queue, 'host': a.host, 'action': a.action, 'by': a.by,
               'before': before.status if before else None}
    if a.dry_run:
        print(json.dumps(dict(summary, dry_run=True)))
        return 0
    try:
        node = node_record.set_status(a.queue, a.host, STATUS[a.action], username=a.by,
                                      reason=f'{a.action}: {a.note}' if a.note else a.action)
    except Exception as exc:  # noqa: BLE001 - recorded and reported, never silent
        log.error('%s %s/%s failed: %s: %s', a.action, a.queue, a.host, type(exc).__name__, exc)
        log_epicprod_action(
            'script', 'node_guard_set', subject_type='panda_node',
            subject_key=f'{a.queue}/{a.host}', username=a.by, outcome='error',
            sublevel='normal', live_default=False,
            message=f'node guard {a.queue} {a.host}: {a.action} by {a.by} failed: {exc}',
            action_taken=a.action, note=a.note)
        print(json.dumps(dict(summary, error=f'{type(exc).__name__}: {exc}')))
        return 1
    log_epicprod_action(
        'script', 'node_guard_set', subject_type='panda_node', subject_key=f'{a.queue}/{a.host}',
        username=a.by, outcome=node.status, sublevel='normal', live_default=True,
        message=f'node guard {a.queue} {a.host}: {a.action} by {a.by}'
                + (f' ({a.note})' if a.note else '') + f'; status {node.status}',
        action_taken=a.action, note=a.note, status=node.status)
    print(json.dumps(dict(summary, after=node.status)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
