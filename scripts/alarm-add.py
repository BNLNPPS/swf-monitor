#!/usr/bin/env python3
"""alarm-add.py — add an alarm's configuration row, email off.

An alarm of the alarm engine is a module under
``alarms/swf_alarms/alarms/<name>.py`` and one configuration row, an
Entry of kind ``alarm`` in context ``swf-alarms`` whose ``data.entry_id``
is ``alarm_<name>`` (docs/alarms.md, Adding a New Alarm). This script
writes that row. It is written with email off (``data.enabled`` false);
only Torre turns an alarm's email on. A row that already exists is left
as it is.

Django-bootstrap standalone script, by hand::

    cd /data/wenauseic/github/swf-monitor/src
    /opt/swf-monitor/current/.venv/bin/python ../scripts/alarm-add.py stash_given_up \\
        --title 'Stash outputs given up' --severity alarm \\
        --description '...' --by 'Torre Wenaus via swf-1' --reason '...' [--dry-run]

The last stdout line is a JSON summary; progress goes to stderr.
Exit codes: 0 ok · 1 error.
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

from monitor_app.epicprod_logging import log_epicprod_action  # noqa: E402
from monitor_app.models import Entry, EntryContext  # noqa: E402

log = logging.getLogger('alarm-add')
SEVERITIES = ('info', 'warning', 'alarm', 'ping')


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument('name', help='the module name under alarms/swf_alarms/alarms/')
    parser.add_argument('--title', required=True)
    parser.add_argument('--description', required=True,
                        help="the alarm's text, shown with each of its events")
    parser.add_argument('--severity', choices=SEVERITIES, required=True)
    parser.add_argument('--by', required=True, help='who decided the alarm, and through what')
    parser.add_argument('--reason', required=True)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)

    module = os.path.join(THIS_DIR, '..', 'alarms', 'swf_alarms', 'alarms', f'{args.name}.py')
    if not os.path.exists(module):
        log.error('no alarm module at %s', module)
        print(json.dumps({'ok': False, 'error': f'no module {args.name}'}))
        return 1
    entry_id = f'alarm_{args.name}'
    existing = Entry.objects.filter(kind='alarm', context='swf-alarms',
                                    data__entry_id=entry_id).first()
    if existing is not None:
        log.info('%s exists; left as it is', entry_id)
        print(json.dumps({'ok': True, 'entry_id': entry_id, 'created': False}))
        return 0
    data = {'entry_id': entry_id, 'enabled': False, 'severity': args.severity,
            'params': {}, 'recipients': [], 'renotification_window_hours': 0,
            'operator': args.by, 'reason': args.reason}
    if args.dry_run:
        print(json.dumps({'ok': True, 'entry_id': entry_id, 'would_create': data}))
        return 0
    Entry.objects.create(kind='alarm', context=EntryContext.objects.get(name='swf-alarms'),
                         title=args.title,
                         content=args.description, data=data)
    log_epicprod_action('alarm-add', 'alarm_add', outcome='ok', sublevel='low',
                        live_default=False, message=f'{entry_id} added, email off',
                        subject_type='alarm', subject_key=entry_id,
                        severity_configured=args.severity, username=args.by,
                        reason=args.reason)
    log.info('%s added, email off', entry_id)
    print(json.dumps({'ok': True, 'entry_id': entry_id, 'created': True}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
