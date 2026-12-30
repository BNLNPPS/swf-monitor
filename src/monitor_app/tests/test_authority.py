"""Authority: the truth table, the two gates, and the declarations.

docs/AUTHORITY.md. Plain assertions over the real modules; the database is
the test database Django gives every TestCase.
"""

import asyncio
import importlib.util
import json
import threading
from pathlib import Path
from unittest import mock

from asgiref.sync import async_to_sync, sync_to_async
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import OperationalError
from django.test import (RequestFactory, SimpleTestCase, TestCase,
                         override_settings)
from rest_framework.authentication import (SessionAuthentication,
                                           TokenAuthentication)
from rest_framework.authtoken.models import Token
from rest_framework.decorators import (api_view, authentication_classes,
                                       permission_classes)
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from monitor_app import authority as A
from monitor_app.middleware import (AUTHORITY_EXEMPT_URL_NAMES,
                                    AuthorityGateMiddleware,
                                    TunnelAuthentication,
                                    TunnelAuthMiddleware)
from monitor_app.models import SysConfig, UserPreference
from monitor_app.sse_views import _sse_auth_user


class AuthorityRuleTests(TestCase):

    def test_may_act_truth_table(self):
        cases = [
            ({'eic': True, 'rights': None}, True),
            ({'eic': True, 'rights': 'read'}, False),
            ({'eic': False, 'rights': None}, False),
            ({'eic': False, 'rights': 'basic'}, True),
            ({'eic': None, 'rights': 'basic'}, True),
            ({'eic': None, 'rights': 'ops'}, True),
            ({'eic': None, 'rights': 'read'}, False),
            ({'eic': None, 'rights': None}, False),
        ]
        for record, expected in cases:
            self.assertEqual(A.may_act(record), expected, record)
        self.assertFalse(A.may_act('nobody-here'))

    def test_setters_write_their_own_field_only(self):
        A.set_rights('u', 'basic')
        A.set_eic('u', False, github='u-gh')
        record = A.get_authority('u')
        self.assertEqual((record['eic'], record['rights'], record['github']),
                         (False, 'basic', 'u-gh'))
        A.set_eic('u', None)
        self.assertEqual(A.get_authority('u')['rights'], 'basic')
        with self.assertRaises(A.AuthorityError):
            A.set_rights('u', 'admin')
        with self.assertRaises(ValueError):
            UserPreference.set_pref('u', A.AUTHORITY_KEY, {})

    def test_may_set_priority_needs_pac_or_ops_and_authority(self):
        cases = [
            ({'eic': True, 'rights': None, 'pac': False}, False),
            ({'eic': True, 'rights': None, 'pac': True}, True),
            ({'eic': False, 'rights': None, 'pac': True}, False),
            ({'eic': None, 'rights': 'ops', 'pac': False, 'ops': True}, True),
            ({'eic': True, 'rights': None, 'pac': False, 'ops': True}, True),
            ({'eic': None, 'rights': 'basic', 'pac': False}, False),
            ({'eic': None, 'rights': 'basic', 'pac': True}, True),
            ({'eic': True, 'rights': 'read', 'pac': True}, False),
        ]
        for record, expected in cases:
            self.assertEqual(A.may_set_priority(record), expected, record)

    def test_roles_are_flags_beside_rights(self):
        A.set_rights('p', 'basic')
        A.set_pac('p', True)
        A.set_ops('p', True)
        record = A.get_authority('p')
        self.assertEqual((record['rights'], record['pac'], record['ops']),
                         ('basic', True, True))
        self.assertTrue(A.is_ops(record) and A.may_set_priority(record))
        A.set_pac('p', False)
        self.assertEqual(A.get_authority('p')['rights'], 'basic')
        self.assertFalse(A.get_authority('p')['pac'])
        self.assertTrue(A.get_authority('p')['ops'])

    def test_failed_check_keeps_eic_and_clears_on_observation(self):
        A.set_eic('f', True, github='f-gh')
        A.set_check_failed('f', 'no stored GitHub token')
        record = A.get_authority('f')
        self.assertEqual((record['eic'], record['check_failed']),
                         (True, 'no stored GitHub token'))
        self.assertTrue(record['check_failed_at'] and A.may_act(record))
        A.set_eic('f', True, github='f-gh')
        record = A.get_authority('f')
        self.assertEqual((record['check_failed'], record['check_failed_at']),
                         ('', ''))
        with self.assertRaises(A.AuthorityError):
            A.set_check_failed('f', '  ')

    def test_endpoint_takes_one_of_observation_or_failure(self):
        from django.test import Client
        client = Client(REMOTE_ADDR='127.0.0.1',
                        HTTP_X_REMOTE_USER=A.AUTHORITY_WRITER)

        def post(authority):
            return client.post('/api/user-authority/',
                               {'username': 'e', 'authority': authority},
                               content_type='application/json')

        self.assertEqual(post({'check_failed': 'GitHub unanswered',
                               'github': 'e-gh'}).status_code, 200)
        self.assertEqual(A.get_authority('e')['check_failed'],
                         'GitHub unanswered')
        self.assertEqual(post({'eic': True, 'check_failed': 'x'}).status_code, 400)
        self.assertEqual(post({'github': 'e-gh'}).status_code, 400)
        self.assertEqual(post({'eic': True}).status_code, 200)
        self.assertEqual(A.get_authority('e')['check_failed'], '')

    def test_former_ops_rung_reads_as_the_role_and_clears_to_basic(self):
        A.set_rights('o', 'ops')
        record = A.get_authority('o')
        self.assertTrue(record['ops'] and A.is_ops(record) and A.may_act(record))
        A.set_ops('o', False)
        record = A.get_authority('o')
        self.assertEqual((record['rights'], record['ops']), ('basic', False))


class TunnelIdentityTests(TestCase):

    def test_no_header_means_no_identity(self):
        request = RequestFactory().post('/api/x/', REMOTE_ADDR='127.0.0.1',
                                        HTTP_AUTHORIZATION='Token nope')
        self.assertIsNone(TunnelAuthentication().authenticate(request))
        request = RequestFactory().post('/api/x/', REMOTE_ADDR='127.0.0.1',
                                        HTTP_X_REMOTE_USER='someone')
        user, _ = TunnelAuthentication().authenticate(request)
        self.assertEqual(user.username, 'someone')


@api_view(['GET', 'POST', 'PUT', 'PATCH', 'DELETE'])
@authentication_classes([TunnelAuthentication, SessionAuthentication,
                         TokenAuthentication])
@permission_classes([AllowAny])
def who(request):
    """An endpoint open to anyone, saying whom it takes the caller for."""
    return Response({'user': request.user.username})


@override_settings(ROOT_URLCONF='swf_monitor_project.urls')
class DeactivatedAccountTests(TestCase):
    """A deactivated account signs nobody in through the tunnel."""

    def setUp(self):
        users = get_user_model().objects
        self.gone = users.create_user('gone', is_active=False)
        self.agent = users.create_user('agent')
        for name in ('gone', 'agent', 'person'):
            A.set_rights(name, 'basic')
        SysConfig.update_config({A.ENFORCE_KEY: True}, username='test')
        self.chain = TunnelAuthMiddleware(AuthorityGateMiddleware(who))

    def call(self, method, name, path='/api/x/', **extra):
        extra = {'REMOTE_ADDR': '127.0.0.1', **extra}
        request = getattr(RequestFactory(), method)(
            path, HTTP_X_REMOTE_USER=name, **extra)
        request.user = AnonymousUser()
        return self.chain(request)

    def test_it_reads_as_a_visitor(self):
        self.assertEqual(self.call('get', 'person').data, {'user': 'person'})
        self.assertEqual(self.call('get', 'gone').data, {'user': ''})
        # Nor does it come back by being named.
        self.gone.refresh_from_db()
        self.assertFalse(self.gone.is_active)

    def test_its_writes_are_refused_where_anyone_may_write(self):
        # Whether or not the authority rule is enforced yet.
        for enforce in (True, False):
            SysConfig.update_config({A.ENFORCE_KEY: enforce}, username='test')
            for method in ('post', 'put', 'patch', 'delete'):
                with self.subTest(enforce=enforce, method=method):
                    self.assertEqual(self.call(method, 'person').data,
                                     {'user': 'person'})
                    response = self.call(method, 'gone')
                    self.assertEqual(response.status_code, 403)
                    answer = json.loads(response.content)
                    self.assertEqual(answer['authority'], 'refused')
                    self.assertIn('gone is deactivated', answer['error'])

    def test_no_authorization_header_lifts_the_refusal(self):
        token = Token.objects.create(user=self.agent).key
        for header in ('x', 'Bearer x', 'Token wrong', f'Token {token}'):
            with self.subTest(header=header):
                response = self.call('post', 'gone', HTTP_AUTHORIZATION=header)
                self.assertEqual(response.status_code, 403)

    def test_a_name_counts_only_from_localhost(self):
        for name in ('person', 'gone'):
            response = self.call('post', name, REMOTE_ADDR='10.42.0.9')
            self.assertEqual(response.data, {'user': ''})
        self.assertFalse(get_user_model().objects.filter(username='person').exists())

    def test_a_page_says_why(self):
        response = self.client.post('/some-page/', REMOTE_ADDR='127.0.0.1',
                                    HTTP_X_REMOTE_USER='gone')
        self.assertContains(response, 'gone is deactivated', status_code=403)
        self.assertTemplateUsed(response, 'monitor_app/authority_refused.html')
        # The account page needs a sign-in, so it is not offered.
        self.assertNotContains(response, 'account page', status_code=403)

    def test_the_lookup_the_mcp_guard_and_teamcomms_share(self):
        self.assertTrue(A.is_deactivated('gone'))
        self.assertFalse(A.is_deactivated('agent'))
        self.assertFalse(A.is_deactivated('no-account-yet'))

    def test_the_message_stream_refuses_its_token(self):
        def answer(user):
            request = RequestFactory().get(
                '/api/messages/stream/',
                HTTP_AUTHORIZATION=f'Token {Token.objects.create(user=user).key}')
            request.user = AnonymousUser()
            return _sse_auth_user(request)
        self.assertEqual(answer(self.agent), self.agent)
        self.assertIsNone(answer(self.gone))

    def test_teamcomms_refuses_it(self):
        try:
            from monitor_app.teamcomms_auth import (AccessError,
                                                    component_permissions)
        except ImportError:
            self.skipTest('TeamComms is not installed')
        self.assertEqual(component_permissions('person')[1], 'member')
        with self.assertRaises(AccessError):
            component_permissions('gone')


class MCPDeactivatedAccountTests(SimpleTestCase):
    """The MCP guard. It asks on a thread of its own, which does not see a
    test's transaction, so the lookup is a stand-in here."""

    def setUp(self):
        patch = mock.patch('swf_monitor_project.mcp_asgi.is_deactivated',
                           side_effect=lambda name: name == 'gone')
        self.lookup = patch.start()
        self.addCleanup(patch.stop)

    async def answer(self, name):
        """(the callers the tools saw, the status the guard sent)."""
        from monitor_app.mcp.common import CALLER
        from swf_monitor_project.mcp_asgi import MCPRequestGuard
        sent, callers = [], []

        async def app(scope, receive, send):
            callers.append(CALLER.get())

        async def send(message):
            sent.append(message)
        await MCPRequestGuard(app)(
            {'type': 'http', 'method': 'POST', 'path': '/mcp/',
             'client': ('127.0.0.1', 1),
             'headers': [(b'x-remote-user', name.encode())]}, None, send)
        return callers, sent[0]['status'] if sent else None

    def test_it_is_refused(self):
        self.assertEqual(async_to_sync(self.answer)('person'), (['person'], None))
        self.assertEqual(async_to_sync(self.answer)('gone'), ([], 403))

    def test_the_check_does_not_wait_for_a_running_tool(self):
        answered, waited = threading.Event(), []

        async def both():
            # A tool holds the thread the database tools share.
            tool = asyncio.ensure_future(
                sync_to_async(lambda: waited.append(answered.wait(20)))())
            await asyncio.sleep(0.1)
            answer = await self.answer('gone')
            answered.set()
            await tool
            return answer
        self.assertEqual(async_to_sync(both)(), ([], 403))
        self.assertEqual(waited, [True])

    def test_without_the_database_nobody_passes(self):
        self.lookup.side_effect = OperationalError('gone away')
        with self.assertLogs('swf_monitor_project.mcp_asgi', 'ERROR'):
            self.assertEqual(async_to_sync(self.answer)('person'), ([], 503))


class RecordWriteIdentityTests(SimpleTestCase):
    """The doers write a task's record with their token; the owner is named
    only without one, so an owner's standing cannot lose the record."""

    def test_token_first_then_owner(self):
        path = Path(__file__).resolve().parents[3] / 'scripts' / 'monitor_api.py'
        spec = importlib.util.spec_from_file_location('monitor_api', path)
        api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(api)
        for token, owner, expected in (
                ('t', 'gone', {'Authorization': 'Token t'}),
                ('', 'person', {'X-remote-user': 'person'}),
                ('', '', {})):
            with (self.subTest(token=token, owner=owner),
                  mock.patch.object(api.urllib.request, 'urlopen') as urlopen):
                api.post_json('http://h/swf-monitor/', '/pcs/api/x/', {'name': 'a b'},
                              {'n': 1}, token, owner=owner)
                request = urlopen.call_args.args[0]
                self.assertEqual(request.full_url,
                                 'http://h/swf-monitor/pcs/api/x/?name=a+b')
                self.assertEqual(request.headers,
                                 {'Content-type': 'application/json', **expected})


@override_settings(ROOT_URLCONF='swf_monitor_project.urls')
class RestGateTests(TestCase):

    def setUp(self):
        self.gate = AuthorityGateMiddleware(lambda request: 'passed')
        self.user = get_user_model().objects.create(username='person')
        SysConfig.update_config({A.ENFORCE_KEY: True}, username='test')

    def _request(self, method, path, user=None, **extra):
        request = getattr(RequestFactory(), method)(path, **extra)
        request.user = user or self.user
        return request

    def test_person_without_authority_is_refused_on_writes_only(self):
        self.assertEqual(self.gate(self._request('get', '/pcs/api/x/')),
                         'passed')
        response = self.gate(self._request('post', '/pcs/api/x/'))
        self.assertEqual(response.status_code, 403)
        self.assertIn('Join GitHub', response.content.decode())

    def test_person_with_authority_passes(self):
        A.set_rights('person', 'basic')
        self.assertEqual(self.gate(self._request('post', '/pcs/api/x/')),
                         'passed')

    def test_read_veto_outranks_membership(self):
        A.set_eic('person', True)
        A.set_rights('person', 'read')
        self.assertEqual(
            self.gate(self._request('post', '/pcs/api/x/')).status_code, 403)

    def test_no_person_is_left_to_the_view(self):
        from django.contrib.auth.models import AnonymousUser
        request = self._request('post', '/api/logs/', user=AnonymousUser(),
                                HTTP_AUTHORIZATION='Token whatever')
        self.assertEqual(self.gate(request), 'passed')

    def test_exempt_writes_pass(self):
        request = self._request('post', '/api/user-rights/')
        self.assertEqual(self.gate(request), 'passed')
        self.assertIn('user-rights', AUTHORITY_EXEMPT_URL_NAMES)

    def test_observing_logs_and_passes(self):
        SysConfig.update_config({A.ENFORCE_KEY: False}, username='test')
        with self.assertLogs('monitor_app.middleware', level='WARNING') as cm:
            self.assertEqual(self.gate(self._request('post', '/pcs/api/x/')),
                             'passed')
        self.assertIn('would refuse', cm.output[0])


@override_settings(ROOT_URLCONF='swf_monitor_project.urls')
class UserAdminCsrfTests(TestCase):
    """The internal face is a session with CSRF in force; the Save button
    must carry the token it was given."""

    def test_rights_write_needs_and_accepts_the_csrf_token(self):
        from django.test import Client
        from django.urls import reverse
        staff = get_user_model().objects.create(username='admin-here',
                                                is_staff=True)
        # A non-localhost address: the internal face. Localhost would be the
        # tunnel, which the middleware exempts from CSRF.
        client = Client(enforce_csrf_checks=True, REMOTE_ADDR='10.42.0.9')
        client.force_login(staff)
        page = client.get(reverse('monitor_app:user_admin'))
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'csrfmiddlewaretoken', page.content)
        token = client.cookies['csrftoken'].value
        url = reverse('monitor_app:user-rights')
        body = '{"username": "someone", "rights": "basic"}'
        refused = client.post(url, body, content_type='application/json')
        self.assertEqual(refused.status_code, 403)
        accepted = client.post(url, body, content_type='application/json',
                               HTTP_X_CSRFTOKEN=token)
        self.assertEqual(accepted.status_code, 200, accepted.content)
        self.assertEqual(A.get_authority('someone')['rights'], 'basic')


class McpDeclarationTests(TestCase):

    def test_every_write_tool_is_guarded_and_declared(self):
        from monitor_app.mcp import mcp
        from monitor_app.mcp.common import AUTHORITY_GUARDED_TOOLS
        import monitor_app.mcp.ai_content  # noqa: F401  registers tools
        import monitor_app.mcp.ai_memory  # noqa: F401
        import monitor_app.mcp.system  # noqa: F401
        import monitor_app.mcp.workflows  # noqa: F401
        try:
            import swf_epicprod.mcp_tools.pcs  # noqa: F401
            import swf_epicprod.mcp_tools.proposals  # noqa: F401
        except ImportError:
            pass
        registered = {name: tool.fn
                      for name, tool in mcp._tool_manager._tools.items()}
        guarded = {name for name, fn in registered.items()
                   if getattr(fn, '__authority_guarded__', False)}
        # Guarded and declared are the same set: a write tool cannot be
        # added without declaring it, and a declared name cannot go stale.
        self.assertEqual(guarded, AUTHORITY_GUARDED_TOOLS & set(registered))
        self.assertFalse(AUTHORITY_GUARDED_TOOLS - set(registered),
                         'declared but not registered')
