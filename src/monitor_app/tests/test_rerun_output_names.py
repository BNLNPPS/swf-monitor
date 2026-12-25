"""A rerun into the original datasets carries its try after the chunk of
its output names: the expected-file inventory expects that name, and the
production record keeps both tries in one unit of work."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest

from monitor_app.epicprod_inventory import build_expected_files_for_task

SCRIPTS = Path(__file__).resolve().parents[3] / 'scripts'
spec = importlib.util.spec_from_file_location('outputs_ingest', SCRIPTS / 'outputs-ingest.py')
ingest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ingest)

BASE = '/RECO/26.12.1/epic_craterlake/DIS/NC/18x275'


class RerunOutputNamesTest(unittest.TestCase):

    def expected(self, **env):
        task_spec = {'csvRows': ['DIS/NC/18x275/run001,hepmc3.tree.root,100,0007'],
                     'env': dict({'DETECTOR_VERSION': '26.12.1', 'DETECTOR_CONFIG': 'epic_craterlake',
                                  'COPYFULL': 'true', 'COPYRECO': 'true', 'COPYLOG': 'true'}, **env)}
        rows = build_expected_files_for_task(SimpleNamespace(panda_task_id=1), spec=task_spec)
        return {r['stage']: r for r in rows}

    def test_expected_names(self):
        first, rerun = self.expected(), self.expected(EPICPROD_SWITCH_OUTPUT_TRY='2')
        self.assertEqual(first['RECO']['did_name'], f'{BASE}/run001.0007.eicrecon.edm4eic.root')
        self.assertEqual(rerun['RECO']['did_name'], f'{BASE}/run001.0007.try2.eicrecon.edm4eic.root')
        self.assertEqual(rerun['FULL']['lfn'], 'run001.0007.try2.edm4hep.root')
        self.assertEqual(rerun['EVGEN']['did_name'], first['EVGEN']['did_name'])
        for stage in ('FULL', 'RECO', 'LOG'):
            self.assertEqual(rerun[stage]['dataset_name'], first[stage]['dataset_name'])

    def test_event_service_closes(self):
        for mark in ('', '.try2'):
            self.assertEqual(ingest.segment_of(f'{BASE}/run001.6789012.0044{mark}.eicrecon.edm4eic.root'),
                             'run001.6789012.0044')

    def test_both_tries_are_one_unit(self):
        for name in ('run001.0007.eicrecon.edm4eic.root', 'run001.0007.try2.eicrecon.edm4eic.root',
                     'run001.0007.try12.edm4hep.root'):
            self.assertEqual(ingest.segment_of(f'{BASE}/{name}'), 'run001.0007')
        self.assertEqual(ingest.segment_of(f'{BASE}/run001.0007.try2.p461.eicrecon.edm4eic.root'),
                         ingest.segment_of(f'{BASE}/run001.0007.p461.eicrecon.edm4eic.root'))
        # A sample whose own name says try keeps it.
        self.assertEqual(ingest.segment_of(f'{BASE}/run.try2.0007.eicrecon.edm4eic.root'), 'run.try2.0007')
