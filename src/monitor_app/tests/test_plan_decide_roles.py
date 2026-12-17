"""Deciding a campaign-plan proposal takes the PAC or operations role:
approving, denying, and undoing either (docs/AUTHORITY.md). A person who
holds neither role is refused before anything is decided."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from ai.models import Proposal


def proposal(subject, status='proposed', action='campaign_plan'):
    return Proposal.objects.create(
        action=action, subject_type='physics_config', subject_key=subject,
        counterpart_key='26.12', payload={'disposition': 'include'},
        comment='test', proposer='test', input_hash=f'h-{subject}-{status}',
        status=status, created_by='test')


class PlanDecideRoleTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create(username='convener-only')
        self.client = APIClient()
        self.client.force_login(self.user)

    def post(self, verb, row, *, pac, **body):
        with patch('monitor_app.authority.may_set_priority', lambda username: pac):
            return self.client.post(f'/ai/api/proposals/{verb}/',
                                    {'ids': [row.pk], **body}, format='json')

    def test_deny_is_refused_without_the_role(self):
        row = proposal('pc1')
        response = self.post('decide', row, pac=False, decision='deny')
        self.assertEqual(response.status_code, 403)
        self.assertIn('Denying a campaign-plan proposal', response.json()['error'])
        self.assertEqual(Proposal.objects.get(pk=row.pk).status, 'proposed')

    def test_approve_is_refused_without_the_role(self):
        row = proposal('pc2')
        response = self.post('decide', row, pac=False, decision='approve')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Proposal.objects.get(pk=row.pk).status, 'proposed')

    def test_deny_goes_through_with_the_role(self):
        row = proposal('pc3')
        response = self.post('decide', row, pac=True, decision='deny')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(Proposal.objects.get(pk=row.pk).status, 'denied')

    def test_undoing_a_denial_is_refused_without_the_role(self):
        row = proposal('pc4', status='denied')
        response = self.post('undo', row, pac=False)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Proposal.objects.get(pk=row.pk).status, 'denied')

    def test_a_proposal_of_another_kind_is_not_refused(self):
        """The role is the plan's: denying another kind of proposal is
        not held to it."""
        row = proposal('some-dataset', action='propagation')
        response = self.post('decide', row, pac=False, decision='deny')
        self.assertNotEqual(response.status_code, 403, response.content)
