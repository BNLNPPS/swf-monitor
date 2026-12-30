"""Accepting a dataset's content keeps what it takes out
(scripts/content-accept.py)."""
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

SCRIPT = Path(__file__).resolve().parents[3] / 'scripts' / 'content-accept.py'
spec = importlib.util.spec_from_file_location('content_accept', SCRIPT)
doer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(doer)

DATASET = '/RECO/26.12.1/c/DIS'
GOOD, STRAY = (f'{DATASET}/run001.{c}.eicrecon.edm4eic.root' for c in ('0001', '0002'))


class Accept(unittest.TestCase):

    def run_it(self, held_after, fault=None):
        finding = {'task': 't', 'dataset': DATASET, 'matched': [{'did': GOOD, 'events': 100}],
                   'orphan_files': [{'did': STRAY, 'file': 'x'}]}
        client = MagicMock()
        client.list_replicas.side_effect = fault
        client.list_replicas.return_value = [{'name': STRAY, 'states': {'EIC-XRD': 'AVAILABLE'}}]
        with patch.object(sys, 'argv', ['x', '--task', 't', '--dataset', DATASET]), \
                patch.object(doer._cv, 'tasks_to_check', return_value=['t']), \
                patch.object(doer._evgen, 'rucio_client', return_value=client), \
                patch.object(doer, 'post_json', return_value='{}') as recorded, \
                patch('pcs.content_validation.datasets_of', return_value=[DATASET]), \
                patch('pcs.content_validation.reconcile', return_value=finding), \
                patch('pcs.content_validation._dataset_files', return_value=held_after), \
                patch('pcs.replaced_copies.keep_seconds', return_value=60), \
                patch('builtins.print') as said:
            code = doer.main()
        out = [json.loads(c.args[0]) for c in said.call_args_list if str(c.args[0]).startswith('{')][-1]
        return code, out, client, recorded

    def test_a_rule_first_then_out(self):
        _code, out, client, recorded = self.run_it({GOOD: 100})
        self.assertEqual([c[0] for c in client.method_calls],
                         ['list_replicas', 'add_replication_rule', 'detach_dids'])
        self.assertEqual(client.add_replication_rule.call_args.kwargs['lifetime'], 60)
        self.assertEqual(client.detach_dids.call_args.args[1], DATASET)
        self.assertEqual(out['detached'], [STRAY])
        recorded.assert_called_once()
        self.assertEqual(recorded.call_args.args[1:3],
                         ('/pcs/api/prod-tasks/record-content-acceptance/', {'name': 't'}))

    def test_a_file_still_there_records_nothing(self):
        code, out, _client, recorded = self.run_it({GOOD: 100, STRAY: 100})
        self.assertEqual((code, out['detached']), (doer.EXIT_VERIFY, []))
        recorded.assert_not_called()

    def test_a_fault_on_the_way_reports_what_left_before_it(self):
        code, out, _client, recorded = self.run_it({GOOD: 100}, fault=RuntimeError('gone'))
        self.assertEqual((code, out['detached'], out['error']), (doer.EXIT_RUCIO, [STRAY], 'taking files out: gone'))
        recorded.assert_not_called()


if __name__ == '__main__':
    unittest.main()
