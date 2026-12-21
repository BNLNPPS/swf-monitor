"""The certificate alarm judges the sites' compute elements from the
harvester reporter's record."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'alarms'))
from swf_alarms.alarms import tls_cert_expiry as alarm

CE = 'osg-ce-2.jlab.org:9619'


def stamp(**offset):
    return (datetime.now(timezone.utc) + timedelta(**offset)).strftime('%Y-%m-%dT%H:%M:%SZ')


class ComputeElementCertificateTests(unittest.TestCase):
    def detect(self, reading):
        cursor = MagicMock()
        cursor.__enter__.return_value = cursor
        cursor.fetchone.return_value = {'value': {'compute_elements': {CE: reading}}}
        client = SimpleNamespace(db_conn=SimpleNamespace(cursor=lambda: cursor))
        return list(alarm.detect(client, {'hosts': '', 'compute_elements': CE}))

    def reading(self, expires, read=None, **more):
        return {'not_after': stamp(**expires), 'read_at': stamp(**(read or {'minutes': -5})),
                'issuer': 'CN=InCommon RSA IGTF Server CA 3,O=Internet2,C=US', 'error': None, **more}

    def test_a_current_certificate_raises_nothing(self):
        self.assertEqual(self.detect(self.reading({'days': 30})), [])

    def test_the_warning_window_and_an_expired_certificate_raise(self):
        for expires, word, key in (({'days': 5, 'hours': 1}, 'expires', 'cert:' + CE),
                                   ({'hours': 3}, 'expires', 'cert:' + CE),
                                   ({'days': -1, 'hours': -2}, 'expired', 'cert:' + CE + ':expired')):
            found, = self.detect(self.reading(expires))
            date = (datetime.now(timezone.utc) + timedelta(**expires)).astimezone(alarm.ET).date()
            self.assertTrue(found.subject.endswith(f'certificate {word} {date}'), found.subject)
            self.assertEqual(found.dedupe_key, key)
            self.assertIn('InCommon RSA IGTF Server CA 3', found.body_context)

    def test_a_failed_read_keeps_the_last_good_one_for_a_day(self):
        self.assertEqual(self.detect(self.reading({'days': 30}, {'hours': -3}, error='timed out')), [])
        late, = self.detect(self.reading({'days': 30}, {'hours': -30}, error='timed out'))
        self.assertIn('unreadable', late.subject)
        self.assertIn('timed out', late.body_context)
        never, = self.detect({'error': 'refused'})
        self.assertIn('unreadable', never.subject)
        still, = self.detect(self.reading({'days': 3}, {'hours': -30}, error='timed out'))
        self.assertIn('certificate expires ', still.subject)


if __name__ == '__main__':
    unittest.main()
