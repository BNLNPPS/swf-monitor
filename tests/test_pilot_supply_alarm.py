"""The pilot_supply alarm raises on the monitor's judgment that a queue is
short of pilots that can start, and on a count that has stopped."""
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'alarms'))
from swf_alarms.alarms import pilot_supply as alarm

QUEUE = 'BNL_OSG_PanDA_1'
SINCE, READ = '2026-12-26T17:34:00+00:00', '2026-12-26T17:46:00+00:00'


class PilotSupplyAlarmTests(unittest.TestCase):
    def detect(self, declared='', queues=None, **changes):
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.fetchone.return_value = {'declared': declared}
        row = {'queue': QUEUE, 'activated': 3200, 'waiting': 78, 'running': 293, 'limit': 600,
               'startable': 72, 'due': 600, 'short': True, 'since': SINCE, 'read_at': READ,
               'unknown': None, **changes}
        data = {'activated_minutes': 15, 'queues': [row] if queues is None else queues}
        client = SimpleNamespace(db_conn=SimpleNamespace(cursor=lambda: cursor),
                                 pilot_supply=lambda: data)
        return list(alarm.detect(client, {}))

    def test_a_shortage_states_its_numbers_and_its_start(self):
        found, = self.detect()
        self.assertEqual(found.dedupe_key, 'pilot_supply:BNL_OSG_PanDA_1')
        self.assertEqual(found.subject, 'BNL_OSG_PanDA_1 short of pilots since 2026-12-26 12:34 ET: '
                                        '72 can start, 600 due')

    def test_enough_pilots_or_a_declared_downtime_raise_nothing(self):
        self.assertEqual(self.detect(short=False), [])
        self.assertEqual(self.detect(declared='in_force'), [])

    def test_a_stopped_count_raises_only_while_jobs_wait(self):
        stopped = {'short': False, 'unknown': 'the waiting pilots are no longer counted'}
        found, = self.detect(**stopped)
        self.assertEqual(found.dedupe_key, 'pilot_supply:BNL_OSG_PanDA_1')
        self.assertIn('no longer counted, last count 2026-12-26 12:46 ET', found.subject)
        self.assertEqual(self.detect(activated=99, **stopped), [])

    def test_a_queue_missing_from_the_report_is_an_error_not_a_recovery(self):
        with self.assertRaises(RuntimeError):
            self.detect(queues=[])


if __name__ == '__main__':
    unittest.main()
