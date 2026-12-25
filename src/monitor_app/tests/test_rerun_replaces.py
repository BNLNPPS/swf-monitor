"""The earlier copies a rerun replaces, from the spec to the job: the
submission writes them into the sandbox by manifest row, and each job's
payload is handed its own row's and no other."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[3] / 'scripts'


def load(name, script):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


submit = load('submit_evgen_replaces', 'submit-evgen-task.py')
dispatcher = load('evgen_dispatcher_replaces', 'evgen_job_dispatcher.py')


class RerunReplacesTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.payload = os.path.join(tmp.name, 'payload')
        os.mkdir(self.payload)
        self.root = os.path.join(tmp.name, 'submit')
        here = os.getcwd()
        self.addCleanup(os.chdir, here)

    def sandbox(self, **spec):
        spec = dict({'csvBase': 'task', 'env': {'EPICPROD_SWITCH_REPLACED_KEEP_S': '172800'},
                     'csvRows': [f'DIS/run001,hepmc3.tree.root,100,{n:04d}' for n in range(12)]}, **spec)
        path = os.path.join(submit._assemble_sandbox(spec, self.root, payload_dir=self.payload), 'sandbox')
        os.chdir(path)
        return path, spec

    def given(self, path, row):
        """What the payload of manifest row ``row`` finds in its environment."""
        with patch.object(dispatcher.subprocess, 'run', return_value=SimpleNamespace(returncode=0)) as run:
            dispatcher.run_row(row, 'task', path)
        listed = run.call_args.kwargs['env'].get('EPICPROD_SWITCH_REPLACES')
        if listed is None:
            return None
        with open(listed) as f:
            return json.load(f)

    def test_each_job_gets_its_own_rows_copies(self):
        replaces = {'2': ['/RECO/a.0001', '/FULL/a.0001'], '12': ['/RECO/a.0011']}
        path, spec = self.sandbox(replaces=replaces)
        # Row 1 has none, and is the start of 12's number.
        for row in range(1, 13):
            self.assertEqual(self.given(path, row), replaces.get(str(row)))
        self.assertEqual(submit._replaces_summary(spec), {'rows': 2, 'files': 3, 'keep_s': 172800})

    def test_nothing_to_replace_ships_nothing(self):
        for spec in ({}, {'replaces': {}}):
            path, _ = self.sandbox(**spec)
            self.assertFalse(os.path.exists('task.replaces'))
            self.assertIsNone(self.given(path, 1))

    def test_an_unreadable_list_replaces_nothing(self):
        path, _ = self.sandbox(replaces={'1': ['/RECO/a.0000']})
        for text in ('1\n', '1\tnot json\n', ''):
            with open('task.replaces', 'w') as f:
                f.write(text)
            self.assertIsNone(self.given(path, 1))
