from datetime import datetime, timedelta, timezone

from django.test import SimpleTestCase

from monitor_app.comp_snapshot import _pilot_supply_part
from monitor_app.pilot_supply import judge

NOW = datetime(2026, 12, 26, 18, 0, tzinfo=timezone.utc)


def pilots(counts, ended=1, **changes):
    """A queue whose readings, two minutes apart, end ``ended`` minutes ago."""
    n = len(counts)
    readings = [[(NOW - timedelta(minutes=ended + 2 * (n - 1 - i))).strftime('%Y-%m-%dT%H:%M:%SZ'), c]
                for i, c in enumerate(counts)]
    return {'limit': 600, 'max_workers': '10000', 'running': 300, 'waiting': 1043,
            'report_age_seconds': 10, 'startable_recent': readings, **changes}


class PilotSupplyTests(SimpleTestCase):
    def test_short_after_ten_minutes_under_half_of_those_due(self):
        verdict = judge(pilots([600] + [72] * 6), 3200, NOW)
        self.assertTrue(verdict['short'])
        self.assertEqual((verdict['startable'], verdict['due']), (72, 600))
        self.assertEqual(verdict['since'], '2026-12-26T17:49:00+00:00')
        self.assertFalse(judge(pilots([600] + [72] * 5), 3200, NOW)['short'])

    def test_a_burst_of_starts_is_not_a_shortage(self):
        self.assertFalse(judge(pilots([100, 120, 140, 160, 300, 200, 250]), 3200, NOW)['short'])

    def test_those_due_follow_the_jobs_and_the_worker_limit(self):
        low = [150] * 10
        self.assertTrue(judge(pilots(low), 3200, NOW)['short'])
        self.assertFalse(judge(pilots(low), 250, NOW)['short'])
        self.assertFalse(judge(pilots([0] * 10), 0, NOW)['short'])
        self.assertFalse(judge(pilots([0] * 10), 99, NOW)['short'])
        self.assertFalse(judge(pilots(low, running=9800), 3200, NOW)['short'])

    def test_an_old_or_missing_count_is_unknown_never_healthy(self):
        self.assertIsNone(judge({'limit': 600}, 3200, NOW))
        for p in (pilots([600] * 5, ended=16), pilots([]), pilots([600] * 5, limit=None)):
            verdict = judge(p, 3200, NOW)
            self.assertTrue(verdict['unknown'])
            self.assertEqual(_pilot_supply_part(p, 3200, 0, 0, startable=verdict)['level'], 'amber')

    def test_the_room_reads_the_pilots_that_can_start(self):
        # 26 December 2026: harvester counted 1,043 waiting while few could
        # start; with those that can start at 600 its own count is no fault.
        p = pilots([72] * 8)
        part = _pilot_supply_part(p, 3200, 0, 1, startable=judge(p, 3200, NOW))
        self.assertEqual(part['level'], 'red')
        self.assertEqual(part['note'], '72 waiting pilots can start, 600 due; short since 12:45 ET')
        p = pilots([600] * 8)
        self.assertEqual(_pilot_supply_part(p, 3200, 0, 0, startable=judge(p, 3200, NOW))['level'], 'green')
