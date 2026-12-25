"""Retries that would make Event Service events a second time are refused
(monitor_app/panda/es_retry.py), before anything is sent
(scripts/panda-task-operation.py)."""
import contextlib
import importlib.util
import io
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.test import TestCase

from monitor_app.panda import es_retry

SCRIPT = Path(__file__).resolve().parents[3] / 'scripts' / 'panda-task-operation.py'
spec = importlib.util.spec_from_file_location('panda_task_operation', SCRIPT)
doer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(doer)

A, B = 'run001.root', 'run002.root'


def attempt(number, jedi=None, status='', **metadata):
    return SimpleNamespace(try_number=number, jedi_task_id=jedi, task_name=f't.try{number}', status_snapshot=status,
                           metadata=metadata)


def part(offset=0, **events):
    """The record of an attempt over ``events`` ({file: events}) from ``offset``."""
    return {'input_offset': offset, 'file_events': {f'{name}.root': n for name, n in events.items()}}


class Rule(unittest.TestCase):

    def why(self, this, later, listed=None, status='finished', ended=None, rows=True, there=None):
        cursor = mock.MagicMock()
        cursor.fetchone.return_value = (rows,)
        connections = mock.MagicMock()
        connections.__getitem__.return_value.cursor.return_value.__enter__.return_value = cursor
        with mock.patch.object(es_retry, '_event_service_tasks', return_value={41479: (status, ended)}), \
                mock.patch.object(es_retry, '_attempts', return_value=(this, later)), \
                mock.patch.object(es_retry, '_listed', return_value=listed or {}), \
                mock.patch('swf_epicprod.event_cleanup.days', return_value=3), \
                mock.patch('pcs.earlier_tries.in_panda', return_value=there or {}), \
                mock.patch('django.db.connections', connections):
            return es_retry.refusals([41479]).get(41479, '')

    def test_the_last_attempt_may_be_retried(self):
        self.assertEqual(self.why(attempt(1, 41479), []), '')
        self.assertEqual(self.why(None, []), '')

    def test_a_later_attempt_over_the_same_events(self):
        whole = {A: [(1, 1000)], B: [(1, 500)]}
        why = self.why(attempt(1, 41479), [attempt(2, 41525, event_service=part(900, run001=100))], whole)
        self.assertIn('Try 2 of the same PCS task (PanDA task 41525) was given 100 of its events', why)
        self.assertIn('a retry of 41479 would make them a second time', why)
        self.assertIn('evgen-es-recovery.py', why)
        # Over events it was never given: a tail, another file.
        for given in (part(1000, run001=100), part(500, run002=20), part(0, run003=10)):
            self.assertEqual(self.why(attempt(1, 41479), [attempt(2, 41525, event_service=given)], whole), '', given)
        # One of them does.
        later = [attempt(2, 41525, event_service=part(1000, run001=100)), attempt(3, 41600, event_service=part(499, run002=1))]
        self.assertIn('Try 3', self.why(attempt(1, 41479), later, whole))

    def test_the_record_of_a_part_is_what_it_was_given(self):
        this = attempt(2, 41479, event_service=part(300, run001=100))
        for offset, refused in ((400, False), (399, True), (200, False), (201, True)):
            why = self.why(this, [attempt(3, 41600, event_service=part(offset, run001=100))], {A: [(1, 100)]})
            self.assertEqual(bool(why), refused, offset)

    def test_an_attempt_that_does_not_say_may_have_any_event(self):
        whole = {A: [(1, 1000)]}
        for later in (attempt(2, 41525), attempt(2, 41525, rerun={'old_files': 'sample', 'covers': {A: 1000}}),
                      attempt(2, 41525, event_service={'input_offset': 5})):
            self.assertIn('was given its events', self.why(attempt(1, 41479), [later], whole))
        # What this one was given is not listed.
        self.assertIn('Try 2', self.why(attempt(1, 41479), [attempt(2, 41525, event_service=part(5000, run001=1))]))

    def test_an_attempt_still_to_be_sent_and_one_that_was_not(self):
        given = {'event_service': part(0, run001=10)}
        self.assertIn('Try 2 of the same PCS task, not in PanDA yet, was given 10',
                      self.why(attempt(1, 41479), [attempt(2, **given)], {A: [(1, 1000)]}))
        failed = attempt(2, status='submit_failed', **given)
        self.assertEqual(self.why(attempt(1, 41479), [failed], {A: [(1, 1000)]}), '')
        # PanDA has it all the same.
        self.assertIn('(PanDA task 41525)', self.why(attempt(1, 41479), [failed], {A: [(1, 1000)]}, there={'t.try2': 41525}))

    def test_an_aborted_task_without_its_event_records(self):
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for days, rows, refused in ((1, True, False), (1, False, True), (4, True, True), (4, False, True), (None, True, False)):
            ended = None if days is None else now - timedelta(days=days)
            why = self.why(attempt(1, 41479), [], status='aborted', ended=ended, rows=rows)
            self.assertEqual('its event records are gone' in why, refused, (days, rows))
        self.assertEqual(self.why(attempt(1, 41479), [], status='failed', ended=now - timedelta(days=30), rows=False), '')

    def test_what_is_read_from_panda(self):
        cursor, connections = mock.MagicMock(), mock.MagicMock()
        connections.__getitem__.return_value.cursor.return_value.__enter__.return_value = cursor
        with mock.patch('django.db.connections', connections), \
                mock.patch('swf_epicprod.evgen_es.LFN_PREFIX', 'group.EIC.esinput.'):
            # JEDI counts a file's events from 0.
            cursor.fetchall.return_value = [('group.EIC.esinput.' + A, 0, 999), (B, 0, 499)]
            self.assertEqual(es_retry._listed(41479), {A: [(1, 1000)], B: [(1, 500)]})
            cursor.fetchall.return_value = [(A, 0, 999), (B, None, None)]
            self.assertEqual(es_retry._listed(41479), {})
            cursor.fetchall.return_value = [(41479, 'failed', None)]
            self.assertEqual(es_retry._event_service_tasks(['41479', 41480]), {41479: ('failed', None)})
            self.assertEqual(cursor.execute.call_args.args[1], [[41479, 41480]])


class Attempts(TestCase):
    """The later tries of a task, from PCS."""

    def test_the_tries_after_it(self):
        from pcs.models import (Campaign, Dataset, EvgenTag, PandaTasks, PhysicsCategory, PhysicsTag, ProdConfig,
                                ProdTask, RecoTag, SimuTag)
        by = {'created_by': 'x'}
        campaign = Campaign.objects.create(name='26.12', **by)
        category, _ = PhysicsCategory.objects.get_or_create(digit=1, defaults={'name': 'Test', **by})
        dataset = Dataset(detector_version='26.12.1', detector_config='epic_craterlake', campaign=campaign,
                          physics_tag=PhysicsTag.objects.create(tag_number=7401, category=category, parameters={}, **by),
                          evgen_tag=EvgenTag.objects.create(tag_number=7401, **by),
                          simu_tag=SimuTag.objects.create(tag_number=7401, **by),
                          reco_tag=RecoTag.objects.create(tag_number=7401, **by), **by)
        dataset.save()
        config = ProdConfig.objects.create(name='test-config', **by)
        one, other = (ProdTask.objects.create(name=name, dataset=dataset, prod_config=config, campaign=campaign,
                                               panda_task_id=jedi, **by)
                      for name, jedi in (('one', 40001), ('other', 40009)))
        for task, number, jedi in ((one, 3, 40003), (one, 2, 40002), (other, 4, 40010)):
            PandaTasks.objects.create(prod_task=task, try_number=number, jedi_task_id=jedi, task_name=f'{task.name}.{number}')

        def tries(jedi):
            this, later = es_retry._attempts(jedi)
            return this and this.try_number, [a.jedi_task_id for a in later]
        self.assertEqual(tries(40002), (2, [40003]))
        self.assertEqual(tries(40003), (3, []))
        # A first submission that only the task records; one PCS does not know.
        self.assertEqual(tries(40001), (None, [40002, 40003]))
        self.assertEqual(tries(50000), (None, []))


class Doer(unittest.TestCase):

    def run_it(self, *argv, refused=None, error=None, items=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch('sys.argv', ['x', *argv]), mock.patch('sys.stdin', io.StringIO(json.dumps(items or []))), \
                mock.patch('django.setup'), \
                mock.patch('monitor_app.panda.es_retry.refusals', return_value=refused or {}, side_effect=error) as look, \
                mock.patch.object(doer, '_reopen_task_datasets', return_value={'ok': True}) as reopened, \
                mock.patch.object(doer, '_run_inside_pclient', return_value=0) as sent, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = doer.main()
        self.look, self.reopened, self.sent, self.err = look, reopened, sent, err.getvalue()
        return code, out.getvalue()

    ONE = ('--operation', 'retry_failures', '--jedi-task-id', '41479')

    def test_a_retry_that_may_be_sent(self):
        self.assertEqual(self.run_it(*self.ONE), (0, ''))
        self.reopened.assert_called_once_with([41479])
        self.sent.assert_called_once()

    def test_a_refused_retry_sends_nothing(self):
        for argv in ((), ('--force-retry',)):
            code, out = self.run_it(*self.ONE, *argv, refused={41479: 'Try 2 was given them.'})
            self.assertEqual((code, json.loads(out)), (1, {
                'operation': 'retry_failures', 'jedi_task_id': 41479, 'ok': False, 'refused': 'events_made_twice',
                'diagnostic': 'Try 2 was given them.', 'result': None}))
            # The line the agent takes its reason from.
            self.assertEqual(self.err, 'ERROR: refused retry_failures on 41479: Try 2 was given them.\n')
            self.reopened.assert_not_called()
            self.sent.assert_not_called()

    def test_a_check_that_fails_refuses(self):
        code, out = self.run_it(*self.ONE, error=RuntimeError('database gone'))
        said = json.loads(out)
        self.assertEqual((code, said['refused'], said['ok']), (1, 'events_not_checked', False))
        self.assertIn('RuntimeError: database gone', said['diagnostic'])
        self.sent.assert_not_called()

    def test_only_failure_retries_are_checked(self):
        for operation, reopened in (('increase_attempts', True), ('pause', False), ('finish', False)):
            code, _out = self.run_it('--operation', operation, '--jedi-task-id', '41479', refused={41479: 'no'})
            self.assertEqual((code, self.look.called, self.reopened.called, self.sent.called), (0, False, reopened, True))

    def test_a_batch_sends_the_others(self):
        items = [{'operation_id': 'a', 'jedi_task_id': 41479}, {'operation_id': 'b', 'jedi_task_id': '41480'}]
        batch = ('--batch', '--operation', 'retry_failures')
        self.assertEqual(self.run_it(*batch, items=items, refused={41479: 'Try 2 was given them.'})[0], 0)
        self.reopened.assert_called_once_with([41480])
        refused = self.sent.call_args.args[0].refused
        client = mock.Mock()
        client.retryTask.return_value = (0, (0, 'ok'))
        client.getTaskStatus.return_value = (0, 'running')
        # As the inner process reads it.
        refused = json.loads(json.dumps(refused))
        with mock.patch.object(doer, '_sandbox_available', return_value=(True, '')) as sandbox, \
                contextlib.redirect_stderr(io.StringIO()):
            first, second = doer._run_batch_panda_operations(
                client, 'retry_failures', items, verify_timeout=0, poll_interval=1, send_interval=0,
                refused=refused)['results']
        self.assertEqual((first['operation_id'], first['accepted'], first['refused'], first['diagnostic']),
                         ('a', False, 'events_made_twice', 'Try 2 was given them.'))
        self.assertEqual((second['operation_id'], second['accepted']), ('b', True))
        self.assertEqual([c.args[0] for c in client.retryTask.call_args_list], [41480])
        sandbox.assert_called_once()
        # None left to send.
        self.run_it(*batch, items=items, refused={41479: 'x', 41480: 'x'})
        self.reopened.assert_not_called()


if __name__ == '__main__':
    unittest.main()
