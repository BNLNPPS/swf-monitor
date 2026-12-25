"""The stash drain counts canary and trial outputs apart from production
(swf-epicprod docs/RUCIO_FAILOVER_STASH.md)."""
import importlib.util
import os
from unittest import TestCase, mock

SCRIPTS = os.path.join(os.path.dirname(__file__), '..', '..', '..', 'scripts')


def load():
    spec = importlib.util.spec_from_file_location('stash_drain', os.path.join(SCRIPTS, 'stash-drain.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestsApart(TestCase):
    def run_pass(self, owes, outcome):
        drain = load()
        summary = {'home': [], 'deferred': [], 'failed': [], 'unanswered': 0, 'moved': 0,
                   'missing_at_stash': 0, 'tests_unregistered': 0}
        state = {}
        with mock.patch.object(drain, 'register_in_place', return_value=(outcome, 'size mismatch')), \
                mock.patch.object(drain, 'save_state'), \
                mock.patch.object(drain._reg._evgen, 'rucio_client'):
            drain.register_all([(1, {'stashed_as': owes, 'owes': owes, 'events': 1}, None)],
                               state, 'BNL-XRD', summary)
        return drain, summary, state

    def test_a_test_output_leaves_the_pass_clean(self):
        for outcome in ('deferred', 'failed', 'missing'):
            _drain, summary, state = self.run_pass('/TEST/canary/x.root', outcome)
            self.assertEqual((summary['failed'], summary['unanswered'], summary['tests_unregistered']),
                             ([], 0, 1))
            self.assertEqual(state['/TEST/canary/x.root']['outcome'], outcome)

    def test_a_production_output_still_counts(self):
        _drain, summary, _state = self.run_pass('/RECO/26.12.1/x.root', 'deferred')
        self.assertEqual((summary['unanswered'], summary['tests_unregistered']), (1, 0))
        _drain, summary, _state = self.run_pass('/RECO/26.12.1/x.root', 'failed')
        self.assertEqual((len(summary['failed']), summary['tests_unregistered']), (1, 0))

    def test_only_production_outputs_are_given_up(self):
        drain = load()
        spent = {'attempts': drain.MAX_ATTEMPTS, 'outcome': 'failed'}
        state = {n: dict(spent, owes=n) for n in ('/TEST/canary/x.root', '/RECO/y.root')}
        self.assertEqual(drain.given_up(state), ['/RECO/y.root'])
