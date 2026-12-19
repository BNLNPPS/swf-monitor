"""How the Logs page groups the users and instances records carry."""
from django.test import SimpleTestCase

from monitor_app.log_names import (
    AUTOMATION, BY_HAND, OTHER, SESSIONS, grouped, instance_label,
    recorded_user, user_filter_value, user_label)

NAMES = {'wenaus': 'Torre Wenaus', 'Torre Wenaus': 'Torre Wenaus',
         'claude-ec2dev': 'Claude AI', 'osgsub01-reporter': 'OSG reporter'}


class LogNamesTest(SimpleTestCase):
    def test_users(self):
        for recorded, label in {
                'wenaus': 'Torre Wenaus', 'Torre Wenaus': 'Torre Wenaus',
                'swf-1': SESSIONS, 'swf-watch': SESSIONS, 'claude-ec2dev': SESSIONS,
                "swf-1 (Torre's go 10/29)": SESSIONS, 'codex/swf-3': SESSIONS,
                'Torre Wenaus via swf-1': SESSIONS, 'mcp:swf-1': SESSIONS,
                'cron': AUTOMATION, 'front_cron': AUTOMATION, 'live-watch': AUTOMATION,
                'osgsub01-reporter': AUTOMATION, 'auto:traced': AUTOMATION,
                '41354 drained': OTHER, 'JEDI': OTHER}.items():
            self.assertEqual(user_label(recorded, NAMES), label, recorded)
        self.assertEqual(user_label('newuser', NAMES, agent=True), 'newuser')

    def test_a_login_selects_its_person_and_other_names_themselves(self):
        self.assertEqual(user_filter_value('wenaus', NAMES), 'Torre Wenaus')
        self.assertEqual(user_filter_value('front_cron', NAMES), 'front_cron')
        self.assertEqual(user_filter_value(SESSIONS, NAMES), SESSIONS)
        self.assertEqual(user_filter_value(None, NAMES), '')

    def test_recorded_user(self):
        self.assertEqual(recorded_user('data-agent-zyang2-4446', {}), 'zyang2')
        self.assertEqual(recorded_user('web', {'username': 'sfazio'}), 'sfazio')
        self.assertEqual(recorded_user('ops-agent', None), '')

    def test_instances(self):
        self.assertEqual(instance_label('epicprod', 'ops-agent'), 'ops-agent')
        self.assertEqual(instance_label('epicprod', 'swf-3'), BY_HAND)
        self.assertEqual(instance_label('base_agent', 'data-agent-zyang2-4446'),
                         'data-agent-zyang2')
        self.assertEqual(instance_label('swf-monitor', 'pandaserver02.sdcc.bnl.gov'),
                         'pandaserver02.sdcc.bnl.gov')

    def test_groups_follow_the_names(self):
        self.assertEqual(grouped([(AUTOMATION, 9), ('A', 1), ('B', 2), ('A', 3)]),
                         [('A', 4), ('B', 2), (AUTOMATION, 9)])
