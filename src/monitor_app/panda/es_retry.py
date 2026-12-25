"""Which Event Service attempts PanDA must not retry.

PanDA's retry of an Event Service task makes new jobs for its unfinished input
files. They skip the events the task's own ``jedi_events`` rows show as done
and read every other event of the file. PanDA knows nothing of the PCS task's
other attempts, so a retry makes events twice where

- a later attempt was given any of the same events, by a recovery, a tail or a
  rerun of the whole task. Of the attempts given an event only the last may
  still make it;
- the rows are gone. The cleanup deletes those of an aborted task a few days
  after it ends (``swf_epicprod.event_cleanup``), and nothing in PanDA then
  tells which events were made.

(swf-epicprod docs/EPICPROD_RETRIES.md, What each level needs to still exist.)
"""
from datetime import datetime, timedelta, timezone

INSTEAD = ('Read what is still missing with swf-epicprod scripts/evgen-es-recovery.py '
           '(a sample with EVGEN input), or rerun the task.')


def refusals(jedi_task_ids):
    """``{JEDI task: why its retry is refused}``. A task that runs no Event
    Service, or that may be retried, is not in it. Raises where PanDA or PCS
    cannot be read."""
    out = {}
    for jedi, (status, ended) in _event_service_tasks(jedi_task_ids).items():
        why = _rows_gone(jedi, status, ended) or _given_since(jedi)
        if why:
            out[jedi] = f'{why} {INSTEAD}'
    return out


def _event_service_tasks(jedi_task_ids):
    from django.db import connections
    with connections['panda'].cursor() as cursor:
        cursor.execute('SELECT jeditaskid, status, endtime FROM doma_panda.jedi_tasks '
                       'WHERE jeditaskid = ANY(%s) AND COALESCE(eventservice, 0) <> 0',
                       [[int(i) for i in jedi_task_ids]])
        return {int(jedi): (status, ended) for jedi, status, ended in cursor.fetchall()}


def _rows_gone(jedi, status, ended):
    """Why PanDA cannot tell which events the task made, or ''. Only an
    aborted task is both retried by PanDA and cleaned."""
    if status != 'aborted':
        return ''
    from django.db import connections
    from swf_epicprod import event_cleanup
    days = event_cleanup.days()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if ended is None or ended > now - timedelta(days=days):
        with connections['panda'].cursor() as cursor:
            cursor.execute('SELECT EXISTS (SELECT 1 FROM doma_panda.jedi_events WHERE jeditaskid = %s)', [jedi])
            if cursor.fetchone()[0]:
                return ''
    return (f'Task {jedi} is aborted and its event records are gone, or due to be deleted (kept {days} days), '
            'so a retry would make again the events it has already made.')


def _given_since(jedi):
    """Which later attempt was given events this one was given, or ''."""
    from pcs.earlier_tries import asked_of, common, in_panda, total
    this, later = _attempts(jedi)
    names = [a.task_name for a in later if _unsent(a) and a.task_name]
    there = in_panda(names) if names else {}
    later = [a for a in later if not _unsent(a) or a.task_name in there]
    if not later:
        return ''
    mine = (asked_of(this) if this and (this.metadata or {}).get('event_service') else {}) or _listed(jedi)
    for attempt in later:
        # One over part of the sample says so on its record. Any other reruns
        # the whole task, or cannot be told what it was given.
        theirs = asked_of(attempt) if (attempt.metadata or {}).get('event_service') else {}
        shared = common(mine, theirs) if mine and theirs else None
        if shared is None or total(shared):
            events = f'{total(shared):,} of its events' if shared else 'its events'
            other = attempt.jedi_task_id or there.get(attempt.task_name)
            return (f'Try {attempt.try_number} of the same PCS task'
                    + (f' (PanDA task {other})' if other else ', not in PanDA yet,')
                    + f' was given {events}, and a retry of {jedi} would make them a second time.')
    return ''


def _attempts(jedi):
    """The attempt PanDA task ``jedi`` is, or None, and the tries after it."""
    from pcs.models import PandaTasks, ProdTask
    this = PandaTasks.objects.filter(jedi_task_id=jedi).first()
    if this:
        return this, list(PandaTasks.objects.filter(prod_task_id=this.prod_task_id, try_number__gt=this.try_number)
                          .order_by('try_number'))
    # A first submission from before attempts were recorded.
    task = ProdTask.objects.filter(panda_task_id=jedi).first()
    return None, list(PandaTasks.objects.filter(prod_task=task).order_by('try_number')) if task else []


def _unsent(attempt):
    return not attempt.jedi_task_id and attempt.status_snapshot == 'submit_failed'


def _listed(jedi):
    """``{input file: spans}`` PanDA lists as a task's input, one-based as
    ``asked_of`` gives them (JEDI counts from 0)."""
    from django.db import connections
    from swf_epicprod.evgen_es import LFN_PREFIX
    out = {}
    with connections['panda'].cursor() as cursor:
        cursor.execute('SELECT c.lfn, c.startevent, c.endevent FROM doma_panda.jedi_dataset_contents c '
                       'JOIN doma_panda.jedi_datasets d ON d.jeditaskid = c.jeditaskid AND d.datasetid = c.datasetid '
                       "WHERE c.jeditaskid = %s AND d.type = 'input'", [jedi])
        for lfn, first, last in cursor.fetchall():
            if first is None or last is None:
                return {}
            out.setdefault(lfn.removeprefix(LFN_PREFIX), []).append((int(first) + 1, int(last) + 1))
    return out
