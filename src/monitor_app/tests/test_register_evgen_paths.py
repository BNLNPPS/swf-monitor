"""register-evgen-rucio.py's DID and PFN for a door path: the deterministic
form EIC-XRD expects (prefix //cache/eic/EPIC), so add_replicas accepts it.
And the rule that keeps a registered dataset on disk."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

from rucio.common.exception import (DataIdentifierAlreadyExists, DuplicateRule,
                                    InsufficientAccountLimit)

SCRIPTS = Path(__file__).resolve().parents[3] / 'scripts'
spec = importlib.util.spec_from_file_location('register_evgen_rucio',
                                              SCRIPTS / 'register-evgen-rucio.py')
reg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reg)

DIR = '/EVGEN/EW_BSM/ALP/madgraph5-3.7.0-1.0/aem-axem/10x110/ma_1.0'
FILE = DIR + '/madgraph5-3.7.0-1.0_aem-axem_10x110_ma_1.0_run000.hepmc3.tree.root'


class PlanDatasetsTests(unittest.TestCase):
    def test_base_is_the_cache_area(self):
        self.assertEqual(reg.XRD_BASE, '/cache/eic/EPIC')

    def test_name_and_pfn_from_a_cache_door_path(self):
        datasets = reg.plan_datasets([(reg.XRD_BASE + FILE, 10956266)],
                                     {reg.XRD_BASE + FILE: '0a1b2c3d'})
        self.assertEqual(list(datasets), [DIR])
        entry, = datasets[DIR]
        self.assertEqual(entry['name'], FILE)
        self.assertEqual((entry['scope'], entry['bytes'], entry['adler32']),
                         ('epic', 10956266, '0a1b2c3d'))
        self.assertEqual(entry['pfn'],
                         f'{reg.XRD_DOOR}//cache/eic/EPIC/{FILE}')
        self.assertTrue(entry['pfn'].startswith(
            'root://dtn-rucio.jlab.org:1094//cache/eic/EPIC//EVGEN/'))


class KeptOnDiskTests(unittest.TestCase):
    """Registering a dataset leaves it held at EIC-XRD by a lasting rule."""

    def setUp(self):
        self.client = MagicMock()
        self.client.list_files.return_value = [{'name': FILE}]
        self.client.add_replication_rule.return_value = ['new']
        self.client.get_replication_rule.return_value = {'state': 'OK'}

    def register(self):
        datasets = reg.plan_datasets([(reg.XRD_BASE + FILE, 1)], {reg.XRD_BASE + FILE: '0a'})
        with patch.object(reg, 'rucio_client', return_value=self.client):
            record, = reg.register(datasets)
        return record

    def rule_there(self, *rules):
        self.client.add_replication_rule.side_effect = DuplicateRule('there')
        self.client.list_did_rules.return_value = [
            {'id': i, 'rse_expression': rse, 'expires_at': expires} for i, rse, expires in rules]

    def test_a_new_dataset_gets_a_rule_with_no_expiry(self):
        record = self.register()
        call, = self.client.add_replication_rule.call_args_list
        self.assertEqual(call.args, ([{'scope': 'epic', 'name': DIR}],))
        self.assertEqual((call.kwargs['rse_expression'], call.kwargs['copies'],
                          call.kwargs['grouping'], call.kwargs['lifetime']),
                         ('EIC-XRD', 1, 'DATASET', None))
        self.assertEqual((record['rule'], record['rule_state'], record['rule_new']),
                         ('new', 'OK', True))

    def test_the_rule_comes_after_the_files_are_attached_and_checked(self):
        self.register()
        order = [c[0] for c in self.client.method_calls]
        self.assertLess(order.index('list_files'), order.index('add_replication_rule'))
        self.client.reset_mock()
        self.client.list_files.return_value = []
        with self.assertRaises(reg.DoerError) as caught:
            self.register()
        self.assertEqual(caught.exception.code, reg.EXIT_VERIFY)
        self.client.add_replication_rule.assert_not_called()

    def test_registering_again_gives_an_older_dataset_its_rule(self):
        self.client.add_dataset.side_effect = DataIdentifierAlreadyExists('there')
        record = self.register()
        self.assertEqual((record['created'], record['rule_new']), (False, True))

    def test_a_lasting_rule_already_there_is_kept(self):
        self.rule_there(('tape', 'JLAB-TAPE-SE', None), ('disk', 'EIC-XRD', None))
        record = self.register()
        self.assertEqual((record['rule'], record['rule_new']), ('disk', False))

    def test_a_rule_that_expires_is_an_error(self):
        self.rule_there(('tape', 'JLAB-TAPE-SE', None), ('disk', 'EIC-XRD', '2027-01-01'))
        with self.assertRaisesRegex(reg.DoerError, 'expires'):
            self.register()

    def test_a_refused_rule_fails_the_registration(self):
        self.client.add_replication_rule.side_effect = InsufficientAccountLimit('quota')
        with self.assertRaisesRegex(reg.DoerError, 'rule at EIC-XRD') as caught:
            self.register()
        self.assertEqual(caught.exception.code, reg.EXIT_RUCIO)


if __name__ == '__main__':
    unittest.main()
