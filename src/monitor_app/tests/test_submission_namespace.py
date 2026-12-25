"""Submission refuses occupied Rucio namespaces without modifying them."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from rucio.common.exception import DataIdentifierNotFound

SCRIPTS = Path(__file__).resolve().parents[3] / 'scripts'
spec = importlib.util.spec_from_file_location('submit_evgen_guard', SCRIPTS / 'submit-evgen-task.py')
submit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(submit)


class SubmissionNamespaceTest(unittest.TestCase):
    def test_jedi_suffixed_dataset_is_collision_without_template_container(self):
        client = MagicMock()
        client.get_did.side_effect = DataIdentifierNotFound()
        client.list_dids.return_value = iter(['group.EIC.test_log.123.123'])
        with patch('rucio.client.Client', return_value=client):
            with self.assertRaisesRegex(RuntimeError, 'test_log.123.123'):
                submit._require_fresh_bnl_namespace({'outDS': 'group.EIC.test'})
        self.assertEqual(client.list_dids.call_args.kwargs['filters'],
                         {'name': 'group.EIC.test_log.*'})
        client.add_dataset.assert_not_called()

    def test_orphan_log_file_is_collision(self):
        client = MagicMock()
        client.get_did.side_effect = DataIdentifierNotFound()
        client.list_dids.side_effect = [iter([]), iter(['group.EIC.test.000001.log.tgz'])]
        with patch('rucio.client.Client', return_value=client):
            with self.assertRaisesRegex(RuntimeError, 'log name already used'):
                submit._require_fresh_bnl_namespace({'outDS': 'group.EIC.test'})

    def test_no_log_and_no_stageout_needs_no_bnl_client(self):
        with patch('rucio.client.Client') as client:
            submit._require_fresh_bnl_namespace({'outDS': 'group.EIC.test', 'noLog': True})
        client.assert_not_called()

    def test_bnl_catalog_error_is_not_absence(self):
        client = MagicMock()
        client.get_did.side_effect = RuntimeError('catalog unavailable')
        with patch('rucio.client.Client', return_value=client):
            with self.assertRaisesRegex(RuntimeError, 'catalog unavailable'):
                submit._require_fresh_bnl_namespace({'outDS': 'group.EIC.test'})

    def precreate(self, client):
        args = SimpleNamespace(canary_stamp=None, trial=False)
        task = {'outDS': 'group.EIC.test', 'outputs': [
            {'dataset': '/fresh', 'level': 'FULL'}, {'dataset': '/second', 'level': 'RECO'}]}
        evgen = SimpleNamespace(RUCIO_SCOPE='epic', rucio_client=lambda: client)
        with patch.object(submit, '_load_sibling', return_value=evgen), \
             patch.object(submit, '_require_fresh_bnl_namespace'):
            return submit._precreate_outputs(task, args)

    def test_second_jlab_collision_does_not_create_first(self):
        client = MagicMock()
        client.get_did.side_effect = [DataIdentifierNotFound(), {'type': 'DATASET'}]
        with self.assertRaisesRegex(RuntimeError, 'epic:/second'):
            self.precreate(client)
        client.add_dataset.assert_not_called()
        client.set_metadata.assert_not_called()
        client.add_replication_rule.assert_not_called()

    def test_jlab_error_does_not_create_anything(self):
        client = MagicMock()
        client.get_did.side_effect = RuntimeError('catalog unavailable')
        with self.assertRaisesRegex(RuntimeError, 'catalog unavailable'):
            self.precreate(client)
        client.add_dataset.assert_not_called()

    def test_fresh_outputs_created_only_after_all_lookups(self):
        client = MagicMock(account='eicprod')
        client.get_did.side_effect = DataIdentifierNotFound()
        result = self.precreate(client)
        calls = [call[0] for call in client.mock_calls]
        self.assertEqual(calls[:4], ['get_did', 'get_did', 'add_dataset', 'add_dataset'])
        self.assertEqual([row['dataset'] for row in result], ['epic:/fresh', 'epic:/second'])
        self.assertTrue(all(row['created'] for row in result))

    # A rerun into the original datasets of its own task.
    RULES = [{'rse_expression': 'EIC-XRD', 'expires_at': None},
             {'rse_expression': 'JLAB-TAPE-SE', 'expires_at': None}]
    HELD = {'type': 'DATASET', 'open': True, 'expired_at': None}

    def rerun(self, dids, rules=None, levels=('FULL', 'RECO'), env=None,
              metadata=None, declared=None, **rerun):
        """The record, or the refusal, of a try 2 whose FULL and RECO
        datasets answer ``dids`` (None: absent)."""
        client = MagicMock(account='eicprod')
        client.get_did.side_effect = [DataIdentifierNotFound() if d is None else d for d in dids]
        client.list_did_rules.return_value = self.RULES if rules is None else rules
        client.get_metadata.return_value = declared or {}
        self.client = client
        task = {'outDS': 'group.EIC.test.try2',
                'outputs': [{'dataset': f'/{level}/v/c/dir', 'level': level, 'metadata': metadata} for level in levels],
                'env': dict({'OUT_RSE': 'EIC-XRD', 'EPICPROD_SWITCH_OUTPUT_TRY': '2'}, **(env or {})),
                'rerun': dict({'try': 2, 'original_datasets': True,
                               'datasets': [f'epic:/{level}/v/c/dir' for level in levels]}, **rerun)}
        args = SimpleNamespace(canary_stamp=None, trial=False)
        evgen = SimpleNamespace(RUCIO_SCOPE='epic', rucio_client=lambda: client)
        with patch.object(submit, '_load_sibling', return_value=evgen), \
             patch.object(submit, '_require_fresh_bnl_namespace'):
            return submit._precreate_outputs(task, args)

    def refused(self, reason, dids=None, **kw):
        with self.assertRaisesRegex(RuntimeError, reason):
            self.rerun(dids or [self.HELD, self.HELD], **kw)
        self.client.add_dataset.assert_not_called()

    def test_rerun_keeps_its_own_datasets_untouched(self):
        record = self.rerun([self.HELD, self.HELD])
        self.assertEqual([(r['dataset'], r['created'], r['rule']) for r in record],
                         [('epic:/FULL/v/c/dir', False, 'kept'), ('epic:/RECO/v/c/dir', False, 'kept')])
        self.assertEqual({c[0] for c in self.client.mock_calls}, {'get_did', 'list_did_rules'})

    def test_rerun_creates_the_datasets_that_are_absent(self):
        record = self.rerun([None, self.HELD])
        self.assertEqual([r['created'] for r in record], [True, False])
        self.assertEqual(self.client.add_dataset.call_count, 1)
        self.assertEqual(self.client.add_dataset.call_args.kwargs['name'], '/FULL/v/c/dir')

    def test_rerun_refuses_a_dataset_that_is_not_the_tasks(self):
        self.refused('already used: epic:/RECO/v/c/dir', datasets=['epic:/FULL/v/c/dir'])
        self.refused('already used', datasets=None)
        self.refused('already used', original_datasets=False)

    def test_rerun_refuses_names_without_its_try(self):
        for value in ('', '3'):
            self.refused('would not carry try 2', env={'EPICPROD_SWITCH_OUTPUT_TRY': value})

    def test_rerun_keeps_the_generated_sample(self):
        # The same events whichever try makes them, so its names carry none.
        for env in ({}, {'EPICPROD_SWITCH_OUTPUT_TRY': ''}):
            record = self.rerun([self.HELD], levels=('EVGEN',), env=env)
            self.assertEqual((record[0]['level'], record[0]['created']), ('EVGEN', False))
        self.refused('not an open dataset', dids=[dict(self.HELD, open=False)], levels=('EVGEN',))

    def test_rerun_refuses_a_rule_that_holds_nothing(self):
        for state in ('SUSPENDED', 'WAITING_APPROVAL', 'INJECT'):
            self.refused(rf'at JLAB-TAPE-SE; not in force: EIC-XRD \({state}\)',
                         rules=[dict(self.RULES[0], state=state), dict(self.RULES[1], state='OK')])
        for state in ('OK', 'REPLICATING', 'STUCK'):
            self.rerun([self.HELD, self.HELD], rules=[dict(self.RULES[0], state=state)])

    def test_rerun_refuses_a_dataset_made_another_way(self):
        ours = {'software_release': '26.12.2-stable', 'geometry_config': 'epic_craterlake', 'is_background_mixed': False}
        with patch('swf_epicprod.payload.register_to_rucio.validate_metadata'):
            for theirs, reason in (
                    ({'software_release': '26.12.1-stable'}, "software_release is '26.12.1-stable' there and '26.12.2-stable' here"),
                    ({'geometry_config': 'epic_bic'}, 'geometry_config'), ({'is_background_mixed': True}, 'is_background_mixed')):
                self.refused(reason, metadata=ours, declared=theirs)
            # The same, in the catalog's own spelling, or not declared.
            for theirs in ({'software_release': '26.12.2-stable', 'is_background_mixed': 'false'}, {}):
                record = self.rerun([self.HELD, self.HELD], metadata=ours, declared=theirs)
                self.assertFalse(any(r['created'] for r in record))

    def test_a_failed_attempt_names_what_it_created(self):
        client = MagicMock(account='eicprod')
        client.get_did.side_effect = DataIdentifierNotFound()
        client.add_dataset.side_effect = [None, RuntimeError('catalog gone')]
        task = {'outDS': 'group.EIC.test', 'outputs': [
            {'dataset': '/first', 'level': 'FULL'}, {'dataset': '/second', 'level': 'RECO'}]}
        evgen = SimpleNamespace(RUCIO_SCOPE='epic', rucio_client=lambda: client)
        with patch.object(submit, '_load_sibling', return_value=evgen), \
             patch.object(submit, '_require_fresh_bnl_namespace'), \
             self.assertRaisesRegex(RuntimeError, 'catalog gone'):
            submit._precreate_outputs(task, SimpleNamespace(canary_stamp=None, trial=False))
        args = SimpleNamespace(panda_tasks_id=7, swf_monitor_url='http://x', task_name='t', token='', owner='')
        with patch.object(submit, '_api_post_json') as post:
            submit._record_submission_failure(args, 'why', task)
            submit._record_submission_failure(args, 'why')
        self.assertEqual([[d['dataset'] for d in call.args[3]['output_datasets']] for call in post.call_args_list],
                         [['epic:/first'], []])

    def test_rerun_refuses_a_dataset_that_would_not_hold_its_files(self):
        self.refused('not an open dataset', dids=[dict(self.HELD, open=False)])
        self.refused('not an open dataset', dids=[dict(self.HELD, type='CONTAINER')])
        self.refused('it expires at 2027', dids=[dict(self.HELD, expired_at='2027-01-01')])
        self.refused('write to BNL-XRD, and its lasting rules are at EIC-XRD, JLAB-TAPE-SE',
                     env={'OUT_RSE': 'BNL-XRD'})
        self.refused('lasting rules are at no storage',
                     rules=[{'rse_expression': 'EIC-XRD', 'expires_at': '2027-01-01'}])

    def test_rerun_refused_on_the_second_dataset_creates_nothing(self):
        self.refused('not an open dataset', dids=[None, dict(self.HELD, open=False)])

    def test_stageout_names_follow_kernel_naming(self):
        names = submit._load_sibling('evgen_dataset_names.py').panda_dataset_names
        self.assertEqual(names({'outDS': 'group.EIC.test', 'stageOutFiles': ['report.json']}),
                         ['group.EIC.test_log/', 'group.EIC.test_report/'])
