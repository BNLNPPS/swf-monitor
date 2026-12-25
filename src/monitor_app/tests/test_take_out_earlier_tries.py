"""The nightly doer that takes out of the datasets what reruns replaced
(scripts/take-out-earlier-tries.py)."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

SCRIPT = Path(__file__).resolve().parents[3] / 'scripts' / 'take-out-earlier-tries.py'
spec = importlib.util.spec_from_file_location('take_out_earlier_tries', SCRIPT)
doer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(doer)


class DoerTest(unittest.TestCase):

    def run_it(self, found, execute=True, on=True, done=None):
        said, tasks = [], [SimpleNamespace(name=f't{i}') for i in range(len(found))]
        client = MagicMock(return_value='client')
        with patch('pcs.commands.reruns_into_original_datasets', return_value=on), \
                patch('pcs.replaced_copies.keep_seconds', return_value=60), \
                patch('pcs.earlier_tries.to_leave', side_effect=found) as look, \
                patch('pcs.earlier_tries.take_out',
                      side_effect=lambda c, leave, *a: len(leave) if done is None else done) as out, \
                patch('swf_epicprod.jlab_auth.rucio_client', client):
            failed = doer.run(tasks, execute, said.append)
        self.looked, self.out, self.client = look, out, client
        return failed, said

    LEAVE = {'leave': [SimpleNamespace(name=f'/RECO/x/f{i}') for i in range(7)], 'stay': []}
    STAY = {'leave': [], 'stay': [(3, 'RECO of the tries before 2: 5 of 10 events are delivered')]}

    def test_off_does_nothing(self):
        failed, said = self.run_it([self.LEAVE], on=False)
        self.assertEqual(failed, 0)
        self.assertIn('is off', said[-1])
        self.looked.assert_not_called()

    def test_it_says_what_it_would_do(self):
        failed, said = self.run_it([self.LEAVE, self.STAY], execute=False)
        self.assertEqual(failed, 0)
        self.out.assert_not_called()
        self.client.assert_not_called()
        self.assertEqual(said[0], 't0: 7 would leave: f0, f1, f2, f3, f4 and 2 more')
        self.assertEqual(said[1], 't1: 3 stay: RECO of the tries before 2: 5 of 10 events are delivered')

    def test_it_takes_them_out_and_goes_on_after_a_fault(self):
        failed, said = self.run_it([RuntimeError('catalog gone'), self.LEAVE, self.STAY])
        self.assertEqual(failed, 1)
        self.assertEqual(said[-1], 'SUMMARY 3 tasks with reruns: 7 files taken out, 3 stay, 1 tasks not done')
        self.assertEqual(self.out.call_count, 1)

    def test_a_file_the_catalog_refused_is_a_fault(self):
        self.assertEqual(self.run_it([self.LEAVE], done=6)[0], 1)
