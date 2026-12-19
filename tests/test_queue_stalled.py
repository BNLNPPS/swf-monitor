"""The stalled-queue alarm separates a queue that takes no pilots, or whose
jobs have waited a day, from an ordinary wait."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'alarms'))
from swf_alarms.alarms import queue_stalled as alarm

QUEUE = 'JLAB_PanDA_1'


def ago(hours):
    """A time as PanDA records it: UTC, with no offset."""
    at = datetime.now(timezone.utc) - timedelta(hours=hours)
    return at.replace(tzinfo=None).isoformat()


class QueueStalledTests(unittest.TestCase):
    def detect(self, queue=QUEUE, declared='', pilots=None, **jobs):
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.fetchone.return_value = {'declared': declared}
        row = {'queue': queue, 'waiting': 2040, 'running': 0, 'waiting_long': 0,
               'pilots': pilots or {}, **jobs}
        client = SimpleNamespace(db_conn=SimpleNamespace(cursor=lambda: cursor),
                                 queue_supply=lambda waiting_hours: {'queues': [row]})
        return list(alarm.detect(client, {}))

    def failing(self, **changes):
        return {'failed': 449, 'first_failed': ago(3), 'last_worked': ago(5), 'running': 0,
                'pending': 10, 'message': 'Condor HoldReason: Failed to authenticate', **changes}

    def test_failing_pilots_raise_with_the_cause(self):
        found, = self.detect(pilots=self.failing())
        self.assertEqual(found.dedupe_key, 'queue_stalled:JLAB_PanDA_1')
        self.assertIn('2,040 jobs waiting, none running; all 449 pilots since', found.subject)
        self.assertIn('Failed to authenticate', found.body_context)

    def test_a_single_waiting_canary_is_enough_when_pilots_fail(self):
        found, = self.detect(waiting=1, pilots=self.failing())
        self.assertIn('1 job waiting', found.subject)

    def test_an_ordinary_wait_raises_nothing(self):
        self.assertEqual(self.detect(pilots=self.failing(failed=0, first_failed=None)), [])
        self.assertEqual(self.detect(pilots=self.failing(failed=4)), [])
        self.assertEqual(self.detect(pilots=self.failing(first_failed=ago(1))), [])
        self.assertEqual(self.detect(pilots=self.failing(running=1)), [])

    def test_a_day_of_waiting_raises_whatever_the_pilots_do(self):
        quiet = {'failed': 0, 'pending': 10}
        self.assertIn('for over 24 h', self.detect(waiting_long=20, pilots=quiet)[0].subject)
        self.assertEqual(self.detect(waiting_long=19, pilots=quiet), [])

    def test_running_idle_unwatched_or_in_downtime_raises_nothing(self):
        for case in ({'running': 1}, {'waiting': 0}, {'queue': 'TESTBED'}, {'declared': 'in_force'}):
            self.assertEqual(self.detect(pilots=self.failing(), waiting_long=99, **case), [], case)


if __name__ == '__main__':
    unittest.main()
