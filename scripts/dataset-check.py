#!/usr/bin/env python3
"""dataset-check.py — the output datasets of ended tasks against the jobs
the tasks were submitted to run (swf-epicprod docs/EPICPROD_VALIDATION.md,
Dataset check; logic in pcs/dataset_check.py).

The prod-ops agent's doer for ``dataset_check``, hourly by cron enqueue.
Reads the JLab catalog and writes only its finding, the cached product
``dataset_check``, which the ``dataset_content`` alarm reads. Django-bootstrap
standalone script, also usable by hand::

    cd /data/wenauseic/github/swf-monitor/src
    source ../../swf-testbed/.venv/bin/activate && source ~/.env
    python ../scripts/dataset-check.py [--dry-run]

``--dry-run`` checks and prints, and keeps nothing.
Prints one ``SUMMARY`` JSON line; exit 1 on failure, or when no task could
be checked.
"""
import argparse
import json
import os
import sys

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(THIS_DIR, '..', 'src'))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'swf_monitor_project.settings')

import django  # noqa: E402
django.setup()

from pcs import dataset_check  # noqa: E402

COUNTS = ('jobs', 'files', 'missing', 'doubled', 'no_file', 'unexpected', 'awaited')


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--dry-run', action='store_true', help='check and print, keep nothing')
    args = ap.parse_args()
    try:
        value = dataset_check.run_cycle(store=not args.dry_run)
    except Exception as exc:  # noqa: BLE001
        print(f'ERROR: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 1
    unsound = [f for f in value['tasks'].values() if not f['sound']]
    for f in unsound:
        print(f"{f['task']} (PanDA {f['jedi_task_id']}): "
              + (f['error'] or ', '.join(f'{k} {f[k]}' for k in COUNTS if f.get(k))))
    errors = sum(bool(f['error']) for f in unsound)
    print('SUMMARY ' + json.dumps({'checked': value['checked'], 'tasks': len(value['tasks']),
                                   'unsound': len(unsound) - errors, 'unread': errors}))
    return 1 if value['checked'] and errors >= value['checked'] else 0


if __name__ == '__main__':
    sys.exit(main())
