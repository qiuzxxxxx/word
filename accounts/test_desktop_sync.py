import gzip
import io
import json
from contextlib import nullcontext
from datetime import timedelta
from urllib.error import HTTPError
from urllib.request import Request
from unittest import SkipTest
from unittest.mock import Mock, patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

if not getattr(settings, 'SERVER_MODE', False):
    raise SkipTest('Desktop sync API tests require web settings.')

from accounts.models import Account, AccountAvatar, DesktopSession, SharedModel, SiteState, UserTokenGrant
from words import desktop_cloud
from words.desktop_cloud import (
    _http_request, _protect_token, _sync_connection, _unprotect_token, open_local_model_request, start_cloud_sync,
)
from words.desktop_views import api_desktop_cloud_login
from words.models import AIModel
from words.secret_vault import encrypt


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=['testserver'])
class DesktopSyncTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.account = Account.objects.create(user=users.create_user('test-learner', password='test-password'))
        self.other = Account.objects.create(user=users.create_user('other-learner'))
        SiteState.objects.create(pk=1, leaderboard_enabled=True)
        response = self.client.post('/api/desktop/login/', {
            'username': self.account.user.username, 'password': 'test-password',
        }, content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.headers = {'HTTP_AUTHORIZATION': 'Bearer ' + response.json()['token']}

    def test_pull_requires_desktop_token_and_logout_revokes_it(self):
        self.assertEqual(self.client.get('/api/desktop/sync/pull/').status_code, 401)
        self.assertEqual(self.client.post('/api/desktop/logout/', **self.headers).status_code, 200)
        self.assertEqual(self.client.get('/api/desktop/sync/pull/', **self.headers).status_code, 401)

    def test_old_desktop_session_is_rejected(self):
        DesktopSession.objects.filter(account=self.account).update(created_at=timezone.now() - timedelta(days=8))
        self.assertEqual(self.client.get('/api/desktop/me/', **self.headers).status_code, 401)

    def test_web_account_can_revoke_desktop_sessions(self):
        response = self.client.post('/login/', {'username': self.account.user.username, 'password': 'test-password'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.post('/my/desktop-sessions/revoke/').status_code, 302)
        self.assertEqual(self.client.get('/api/desktop/me/', **self.headers).status_code, 401)

    @patch('accounts.auth.user_workspace', side_effect=lambda *args: nullcontext())
    def test_nickname_is_editable_on_both_clients_without_changing_login(self, _workspace):
        sync = '/api/desktop/me/?sync_only=1'
        update = '/api/desktop/nickname/'
        self.assertEqual(self.client.post(update, {'nickname': 'Tablet'}, content_type='application/json').status_code, 401)
        signed_in = self.client.post('/login/', {'username': self.account.user.username, 'password': 'test-password'})
        self.assertEqual(signed_in.status_code, 302)
        self.assertEqual(self.client.post('/my/', {'nickname': '  学习者  '}).status_code, 302)
        self.assertEqual(self.client.get(sync, **self.headers).json()['nickname'], '学习者')
        self.assertEqual(self.client.post(update, {'nickname': 'x' * 33}, content_type='application/json',
                                          **self.headers).status_code, 400)
        response = self.client.post(update, {'nickname': '晨读', 'account_id': self.other.pk},
                                    content_type='application/json', **self.headers)
        self.assertEqual(response.json(), {'success': True, 'nickname': '晨读'})
        self.assertContains(self.client.get('/my/'), '晨读')
        self.account.refresh_from_db()
        self.other.refresh_from_db()
        self.assertEqual(self.account.user.username, 'test-learner')
        self.assertEqual(self.other.nickname, '')
        self.assertEqual(self.client.post('/my/', {'nickname': ''}).status_code, 302)
        self.assertEqual(self.client.get(sync, **self.headers).json()['nickname'], '')

    def test_avatar_respects_owner_and_leaderboard_visibility(self):
        own = AccountAvatar.objects.create(account=self.account, image=b'own')
        other = AccountAvatar.objects.create(account=self.other, image=b'other')
        own_url = f'/api/desktop/avatars/{self.account.pk}/{own.version}.webp'
        other_url = f'/api/desktop/avatars/{self.other.pk}/{other.version}.webp'
        result = self.client.get(own_url, **self.headers)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result['Content-Type'], 'image/webp')
        self.assertEqual(result.content, b'own')
        self.assertIn('no-store', result['Cache-Control'])
        self.assertEqual(self.client.get(other_url, **self.headers).status_code, 404)
        self.other.leaderboard_opt_in = True
        self.other.save(update_fields=['leaderboard_opt_in'])
        self.assertEqual(self.client.get(other_url, **self.headers).status_code, 200)
        SiteState.objects.filter(pk=1).update(leaderboard_enabled=False)
        self.assertEqual(self.client.get(other_url, **self.headers).status_code, 404)

    @override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=1024)
    def test_snapshot_requires_valid_revision_and_bounds_decoded_size(self):
        url = '/api/desktop/sync/push/'
        response = self.client.post(url, {'base_revision': 'invalid', 'snapshot': {}},
                                    content_type='application/json', **self.headers)
        self.assertEqual(response.status_code, 400)
        response = self.client.post(url, gzip.compress(b' ' * 2048), content_type='application/json',
                                    HTTP_CONTENT_ENCODING='gzip', **self.headers)
        self.assertEqual(response.status_code, 400)

    def test_checkpoint_rejects_invalid_word_references_before_opening_workspace(self):
        snapshot = {
            'queue': [[123, 0]], 'index': 0, 'mode': 'sequential', 'checkMode': 'none',
            'gateRepeats': 1, 'gateInterleave': 0, 'counts': {'mastered': 0, 'unknown': 0},
            'gateDoneIds': [], 'gateWrongIds': [], 'gateCountedAs': {},
            'position': {'stage': 0, 'round': 1, 'wrong': 0, 'clean': True, 'checked': False},
        }
        with patch('accounts.desktop_api.user_workspace') as workspace:
            response = self.client.post('/api/desktop/learn-resume/', {
                'previous': None, 'revision': str(uuid4()), 'word_keys': True, 'snapshot': snapshot,
            }, content_type='application/json', **self.headers)
            self.assertEqual(response.status_code, 400)
            workspace.assert_not_called()

    def test_cloud_calls_are_scoped_to_sync_endpoints(self):
        with patch('words.desktop_cloud._DESKTOP_HTTP.open') as send:
            with self.assertRaises(OSError):
                _http_request('GET', 'https://example.test', '/api/desktop/me/')
            with _sync_connection(), self.assertRaises(OSError):
                _http_request('GET', 'https://example.test', '/api/desktop/messages/')
            send.assert_not_called()

    def test_ordinary_desktop_login_uses_official_origin(self):
        request = RequestFactory().post('/api/desktop-cloud/login/', {
            'server_url': 'https://example.test', 'username': 'learner', 'password': 'test-only',
        }, content_type='application/json')
        with patch('words.desktop_views.login_to_cloud', return_value=(True, 'OK')) as login:
            self.assertEqual(api_desktop_cloud_login(request).status_code, 200)
            login.assert_called_once_with('https://word.qzx1028.space', 'learner', 'test-only')

    def test_encrypted_session_is_bound_to_server_and_account(self):
        token = _protect_token('fixture-token', 'https://test.example', self.account.pk)
        self.assertEqual(_unprotect_token(token, 'https://test.example', self.account.pk), 'fixture-token')
        self.assertEqual(_unprotect_token(token, 'https://wrong.example', self.account.pk), '')
        self.assertEqual(_unprotect_token(token, 'https://test.example', self.other.pk), '')

    def test_desktop_ai_only_uses_loopback(self):
        with patch('words.desktop_cloud._LOCAL_MODEL_HTTP.open') as send:
            with self.assertRaises(HTTPError):
                open_local_model_request(Request('https://example.test/v1/chat/completions'), 2)
            send.assert_not_called()
            local = Request('http://127.0.0.1:11434/v1/chat/completions')
            open_local_model_request(local, 2)
            send.assert_called_once_with(local, timeout=2)

    def test_web_ai_relays_only_bound_model_and_redacts_key(self):
        key = 'test-private-model-key'
        model = AIModel.objects.create(
            display_name='My model', model_id='real-model', base_url='https://provider.example/v1',
            api_key_encrypted=encrypt(key),
        )
        access = '/api/desktop/ai/access/'
        proxy = '/api/desktop/ai/proxy/'
        body = {
            'ref': f'personal:{model.pk}', 'endpoint': 'https://unused.example',
            'payload': {'model': 'other-model', 'messages': [{'role': 'user', 'content': 'ping'}]},
        }
        with patch('accounts.desktop_api.user_workspace', side_effect=lambda *args: nullcontext()):
            response = self.client.get(access, **self.headers)
            self.assertEqual(response.status_code, 200)
            self.assertIn('no-store', response['Cache-Control'])
            self.assertNotIn(key.encode(), response.content)
            self.assertNotIn(b'provider.example', response.content)
            self.assertEqual(response.json()['models'][0]['ref'], body['ref'])
            headers = {**self.headers, 'HTTP_X_DESKTOP_AI_TICKET': response.json()['ticket']}

            with patch('accounts.desktop_api.open_ai_request') as send:
                self.assertEqual(self.client.post(proxy, body, content_type='application/json',
                                                  **self.headers).status_code, 403)
                send.assert_not_called()
                send.return_value = nullcontext(io.BytesIO(json.dumps({
                    'choices': [{'message': {'content': f'ok {key}', 'extra': key}}],
                    'debug': key,
                }).encode()))
                result = self.client.post(proxy, body, content_type='application/json', **headers)
                self.assertEqual(result.status_code, 200)
                self.assertNotIn(key.encode(), result.content)
                self.assertIn('ok ', result.json()['choices'][0]['message']['content'])
                upstream = send.call_args.args[0]
                self.assertEqual(upstream.full_url, 'https://provider.example/v1/chat/completions')
                self.assertEqual(upstream.get_header('Authorization'), f'Bearer {key}')
                self.assertEqual(json.loads(upstream.data)['model'], 'real-model')

                send.side_effect = HTTPError(upstream.full_url, 401, '', {}, io.BytesIO(key.encode()))
                failed = self.client.post(proxy, body, content_type='application/json', **headers)
                self.assertEqual(failed.status_code, 502)
                self.assertNotIn(key.encode(), failed.content)

            DesktopSession.objects.filter(account=self.account).update(revoked_at=timezone.now())
            self.assertEqual(self.client.post(proxy, body, content_type='application/json', **headers).status_code, 401)

    def test_web_ai_ticket_cannot_cross_sessions_or_access_other_grants(self):
        shared = SharedModel.objects.create(
            name='Shared', model_id='shared-model', endpoint='https://provider.example/v1',
            encrypted_key=encrypt('fixture-key'),
        )
        other_grant = UserTokenGrant.objects.create(
            account=self.other, shared_model=shared, model_id='other-model', endpoint=shared.endpoint,
        )
        access = '/api/desktop/ai/access/'
        proxy = '/api/desktop/ai/proxy/'
        with patch('accounts.desktop_api.user_workspace', side_effect=lambda *args: nullcontext()):
            response = self.client.get(access, **self.headers)
            self.assertEqual([model['ref'] for model in response.json()['models']], [f'shared:{shared.pk}'])
            ticket = response.json()['ticket']
            body = {'ref': f'grant:{other_grant.pk}', 'payload': {'messages': [{'role': 'user', 'content': 'ping'}]}}
            another_login = self.client.post('/api/desktop/login/', {
                'username': self.account.user.username, 'password': 'test-password',
            }, content_type='application/json')
            with patch('accounts.desktop_api.open_ai_request') as send:
                result = self.client.post(proxy, body, content_type='application/json',
                                          HTTP_X_DESKTOP_AI_TICKET=ticket, **self.headers)
                self.assertEqual(result.status_code, 404)
                result = self.client.post(proxy, body, content_type='application/json',
                                          HTTP_X_DESKTOP_AI_TICKET=ticket,
                                          HTTP_AUTHORIZATION='Bearer ' + another_login.json()['token'])
                self.assertEqual(result.status_code, 403)
                send.assert_not_called()

    def test_web_ai_client_is_opt_in_and_reuses_short_lived_ticket(self):
        session = {'token_enc': 'protected-test-token', 'server_url': 'https://test.example'}
        with (
            patch.object(desktop_cloud, 'learning_db', return_value=desktop_cloud.CLOUD_ALIAS),
            patch.object(desktop_cloud, 'read_cloud_session', return_value=session),
            patch.object(desktop_cloud, '_web_ai_account', return_value=(session['server_url'], 'test-login-token')),
            patch.object(desktop_cloud, '_request_web_ai_ticket', return_value=('short-ticket', float('inf'), None)) as authorize,
            patch.object(desktop_cloud, '_http_request', return_value=(200, {}, b'{}')) as send,
            patch.object(desktop_cloud, '_ai_ticket', None),
        ):
            with self.assertRaises(HTTPError):
                desktop_cloud.open_web_ai_request('personal:1', {}, 30)
            authorize.assert_not_called()
            send.assert_not_called()
            session['use_web_models'] = True
            for _ in range(2):
                with desktop_cloud.open_web_ai_request('personal:1', {}, 30) as response:
                    self.assertEqual(response.read(), b'{}')
            authorize.assert_called_once()
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args.kwargs['ai_ticket'], 'short-ticket')

    def test_periodic_check_only_returns_revision_and_skips_unchanged_checkpoint(self):
        with patch('accounts.desktop_api.user_workspace') as workspace:
            status_url = '/api/desktop/me/?sync_only=1'
            status = self.client.get(status_url, **self.headers)
            self.assertEqual(set(status.json()), {'success', 'sync_revision', 'nickname', 'avatar_version'})
            self.assertEqual(status.json()['avatar_version'], '')
            avatar = AccountAvatar.objects.create(account=self.account, image=b'own')
            updated = self.client.get(status_url, **self.headers).json()
            self.assertEqual(updated['avatar_version'], str(avatar.version))
            self.assertEqual(updated['sync_revision'], status.json()['sync_revision'])
            avatar.delete()
            self.assertEqual(self.client.get(status_url, **self.headers).json()['avatar_version'], '')
            checkpoint = self.client.get('/api/desktop/learn-resume/?known_revision=', **self.headers)
            self.assertEqual(checkpoint.json(), {'success': True, 'unchanged': True})
            workspace.assert_not_called()

    def test_automatic_sync_runs_at_startup_after_edits_and_periodically(self):
        class EndSchedule(Exception):
            pass

        now = 0
        waits = []
        attempts = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 1:
                now_at_edit = 1
                wait_until(now_at_edit)
                desktop_cloud._schedule_edit_sync()
                wait_until(2)
                desktop_cloud._schedule_edit_sync()
            elif len(waits) < 4:
                wait_until(now + seconds)
            else:
                raise EndSchedule

        def wait_until(value):
            nonlocal now
            now = value

        wake = Mock()
        wake.__enter__ = Mock(return_value=wake)
        wake.__exit__ = Mock(return_value=False)
        wake.wait.side_effect = wait
        with (
            patch.object(desktop_cloud, '_SYNC_WAKE', wake),
            patch.object(desktop_cloud, '_next_edit_sync', None),
            patch.object(desktop_cloud, '_sync_worker', None),
            patch('words.desktop_cloud.monotonic', side_effect=lambda: now),
            patch('words.desktop_cloud.threading.Thread') as thread,
            patch('words.desktop_cloud.close_old_connections'),
            patch('words.desktop_cloud.read_cloud_session', return_value={'connected': True}),
            patch('words.desktop_cloud.sync_now', side_effect=lambda strategy: attempts.append(now)),
        ):
            start_cloud_sync()
            with self.assertRaises(EndSchedule):
                thread.call_args.kwargs['target']()
            self.assertEqual(attempts, [0, 4.5, 34.5])
            self.assertEqual(waits, [30, 2.5, 30, 30])
