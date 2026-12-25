#!/usr/bin/env python3
"""take-out-earlier-tries.py — take the files a rerun has replaced out of
their datasets, where the rerun's own jobs did not.

The prod-ops agent's doer for the nightly step ``earlier_tries`` of the
``catalog_sync`` chain, also usable by hand. Which files leave is worked out
in ``pcs/earlier_tries.py`` over the datasets as they stand: a whole earlier
sample once its remake has delivered every event asked for, and copies a
rerun's job left in place. Each is kept for the hours of the setting
``rerun_replaced_keep_hours`` under a rule of its own, as the jobs keep
theirs. See swf-epicprod docs/EPICPROD_RETRIES.md (Where a rerun writes).

Without ``--execute`` it says what it would do. With the setting
``rerun_original_datasets`` off it does nothing.

Usage::

    python scripts/take-out-earlier-tries.py [--task NAME] [--execute]
"""
import argparse
import os
import sys

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(THIS_DIR, '..', 'src'))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'swf_monitor_project.settings')

NAMES_SHOWN = 5


def run(tasks, execute, say=print):
    """Work through ``tasks``; returns how many could not be done."""
    from pcs.commands import reruns_into_original_datasets
    from pcs.earlier_tries import take_out, to_leave
    from pcs.replaced_copies import keep_seconds
    if not reruns_into_original_datasets():
        say('SUMMARY the setting rerun_original_datasets is off; nothing done')
        return 0
    keep_s, client = keep_seconds(), None
    seen = out = waiting = failed = 0
    for task in tasks:
        seen += 1
        try:
            found = to_leave(task)
            for count, reason in found['stay']:
                waiting += count
                say(f'{task.name}: {count} stay: {reason}')
            leave = found['leave']
            if not leave:
                continue
            names = [f.name.rpartition('/')[2] for f in leave[:NAMES_SHOWN]]
            more = len(leave) - len(names)
            say(f"{task.name}: {len(leave)} {'leave' if execute else 'would leave'}: {', '.join(names)}"
                + (f' and {more} more' if more else ''))
            if execute:
                if client is None:
                    from swf_epicprod.jlab_auth import rucio_client
                    client = rucio_client()
                done = take_out(client, leave, keep_s, say)
                out += done
                failed += done < len(leave)
        except Exception as exc:  # noqa: BLE001  one task's fault is not the next one's
            failed += 1
            say(f'{task.name}: not done: {type(exc).__name__}: {exc}')
    say(f'SUMMARY {seen} tasks with reruns: {out} files taken out, {waiting} stay'
        + (f', {failed} tasks not done' if failed else ''))
    return failed


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--task', help='this production task alone, by its composed name')
    ap.add_argument('--execute', action='store_true', help='do it; without this, say what would be done')
    args = ap.parse_args()
    import django
    django.setup()
    from pcs.earlier_tries import tasks_with_earlier_tries
    tasks = tasks_with_earlier_tries()
    if args.task:
        tasks = tasks.filter(name=args.task)
    return 1 if run(tasks, args.execute) else 0


if __name__ == '__main__':
    sys.exit(main())
