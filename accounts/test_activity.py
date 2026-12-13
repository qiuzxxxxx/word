from datetime import datetime, timedelta, timezone as utc_timezone
from io import BytesIO
from unittest import SkipTest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

if not getattr(settings, 'SERVER_MODE', False):
    raise SkipTest('Activity tests require the web settings.')

from .activity import API_RETENTION, LOGIN_RETENTION, ONLINE_WINDOW, SharedQuotaExceeded
from .ai_gateway import open_ai_request
from .models import Account, ApiCallEvent, DesktopSession, EmailCode, LoginEvent, SiteState, WorkspaceSyncState
from .registration import code_digest


@override_settings(SECURE_SSL_REDIRECT=False)
class ActivityTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.owner = users.create_superuser(settings.OWNER_USERNAME, password='initial123')
        self.user = users.create_user('activity_reader', password='initial123')
        Account.objects.create(user=self.owner)
        Account.objects.create(user=self.user, email='reader@example.test')
        SiteState.objects.create(pk=1)

    def login(self, client, username, password='initial123'):
        return client.post(reverse('owner_login'), {'username': username, 'password': password})

    def test_registration_setting_blocks_public_signup_but_allows_owner_creation(self):
        signup = reverse('register')
        setting = reverse('control_registration')
        login = reverse('owner_login')
        home = reverse('site_control')
        visitor = Client()
        admin = Client()
        self.assertEqual(self.login(self.client, self.user.username).status_code, 302)
        self.assertEqual(self.client.post(setting, {'enabled': '0'}).status_code, 403)
        self.assertEqual(self.login(admin, self.owner.username).status_code, 302)
        self.assertContains(admin.get(home), '关闭注册')

        email = 'queued@example.test'
        now = timezone.now()
        EmailCode.objects.create(email=email, digest=code_digest(email, '123456'), sent_at=now,
                                 expires_at=now + timedelta(minutes=10))
        self.assertRedirects(admin.post(setting, {'enabled': '0'}), f'{home}#registration')
        self.assertContains(admin.get(home), '开放注册')
        self.assertNotContains(visitor.get(login), f'href="{signup}"')
        self.assertContains(visitor.get(signup), '公开注册已关闭', status_code=403)
        with patch('accounts.registration.send_verification') as send:
            response = visitor.post(signup, {'action': 'send', 'email': 'new@example.test'})
            self.assertEqual(response.status_code, 403)
            send.assert_not_called()
        response = visitor.post(signup, {
            'email': email, 'code': '123456', 'username': 'queued-client', 'password': 'example123',
            'password_confirm': 'example123', 'agree_privacy': 'on', 'privacy_version': settings.PRIVACY_VERSION,
        })
        self.assertEqual(response.status_code, 403)
        self.assertFalse(Account.objects.filter(email=email).exists())
        self.assertEqual(visitor.get(reverse('password_reset')).status_code, 200)
        created = admin.post(reverse('control_new', args=['users']), {
            'username': 'owner-created', 'email': 'created@example.test', 'password': 'example123', 'is_active': 'on',
        })
        self.assertEqual(created.status_code, 302)
        self.assertTrue(Account.objects.filter(user__username='owner-created', user__is_active=True).exists())
        self.assertRedirects(admin.post(setting, {'enabled': '1'}), f'{home}#registration')
        self.assertContains(visitor.get(login), f'href="{signup}"')
        self.assertEqual(visitor.get(signup).status_code, 200)

    def test_online_counts_valid_accounts_once_and_respects_maintenance(self):
        online = reverse('control_online')
        self.assertEqual(self.client.get(online).status_code, 302)
        self.login(self.client, self.user.username)
        self.assertEqual(self.client.get(online).status_code, 403)
        admin = Client()
        self.login(admin, self.owner.username)
        now = timezone.now()

        def assert_count(expected):
            response = admin.get(online)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['count'], expected)
            self.assertIn('no-store', response['Cache-Control'])
            self.assertNotIn('sessionid', response.cookies)

        assert_count(1)
        desktop_user = get_user_model().objects.create_user('desktop_reader', password='initial123')
        desktop = Client()
        result = desktop.post(reverse('desktop_api_login'), {
            'username': desktop_user.username, 'password': 'initial123',
        }, content_type='application/json')
        self.assertEqual(result.status_code, 200)
        desktop_user.refresh_from_db()
        self.assertIsNotNone(desktop_user.last_login)
        assert_count(2)
        self.assertEqual(desktop.post(reverse('desktop_api_logout'),
                                      HTTP_AUTHORIZATION='Bearer ' + result.json()['token']).status_code, 200)
        result = desktop.post(reverse('desktop_api_login'), {
            'username': self.user.username, 'password': 'initial123',
        }, content_type='application/json')
        self.assertEqual(result.status_code, 200)
        session = DesktopSession.objects.get(account_id=self.user.pk)
        assert_count(1)
        self.client.post(reverse('owner_logout'))
        assert_count(1)
        DesktopSession.objects.filter(pk=session.pk).update(last_used_at=now - ONLINE_WINDOW)
        assert_count(0)
        self.assertEqual(desktop.get(reverse('desktop_api_me'), {'sync_only': '1'},
                                     HTTP_AUTHORIZATION='Bearer ' + result.json()['token']).status_code, 200)
        assert_count(1)
        self.assertEqual(desktop.post(reverse('desktop_api_logout'),
                                      HTTP_AUTHORIZATION='Bearer ' + result.json()['token']).status_code, 200)
        assert_count(0)
        self.login(self.client, self.user.username)
        SiteState.objects.filter(pk=1).update(maintenance=True)
        assert_count(0)
        SiteState.objects.filter(pk=1).update(maintenance=False)
        self.assertEqual(admin.post(reverse('control_action', args=['users', self.user.pk]),
                                    {'operation': 'ban'}).status_code, 302)
        assert_count(0)

    def test_web_heartbeat_requires_csrf_and_does_not_touch_the_workspace(self):
        url = reverse('refresh_presence')
        self.assertEqual(self.client.post(url).status_code, 401)
        client = Client(enforce_csrf_checks=True)
        login_url = reverse('owner_login')
        client.get(login_url)
        signed_in = client.post(login_url, {
            'username': self.user.username, 'password': 'initial123',
        }, HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value)
        self.assertEqual(signed_in.status_code, 302)
        old = timezone.now() - ONLINE_WINDOW
        account = Account.objects.get(pk=self.user.pk)
        Account.objects.filter(pk=account.pk).update(web_last_seen_at=old)
        self.assertEqual(client.post(url).status_code, 403)
        self.assertEqual(client.get(url).status_code, 405)
        token = client.cookies['csrftoken'].value
        response = client.post(url, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 204)
        self.assertNotIn('sessionid', response.cookies)
        account.refresh_from_db()
        fresh = account.web_last_seen_at
        self.assertGreater(fresh, old)
        self.assertEqual(client.post(url, HTTP_X_CSRFTOKEN=token).status_code, 204)
        account.refresh_from_db()
        self.assertEqual(account.web_last_seen_at, fresh)
        self.assertFalse(WorkspaceSyncState.objects.filter(account=account).exists())

    def test_dashboard_charts_count_distinct_logins_and_use_the_site_day(self):
        self.login(self.client, self.owner.username)
        now = datetime(2026, 12, 4, 2, tzinfo=utc_timezone.utc)
        login_events = LoginEvent.objects.bulk_create([
            LoginEvent(account_id=self.user.pk, result='success'),
            LoginEvent(account_id=self.user.pk, result='success'),
            LoginEvent(account_id=self.user.pk, result='failed'),
            LoginEvent(account_id=self.owner.pk, result='success'),
        ])
        login_time = datetime(2026, 12, 3, 17, tzinfo=utc_timezone.utc)
        LoginEvent.objects.filter(pk__in=[event.pk for event in login_events]).update(created_at=login_time)
        api_events = [ApiCallEvent.objects.create(source=source, result='success', duration_ms=1)
                      for source in ('probe', 'private')]
        ApiCallEvent.objects.filter(pk__in=[event.pk for event in api_events]).update(created_at=login_time)
        with timezone.override('Asia/Shanghai'), patch('accounts.control.timezone.now', return_value=now):
            response = self.client.get(reverse('site_control'), {'q': 'no-matching-user'})
        self.assertContains(response, '当前在线')
        self.assertContains(response, '公共模型用量')
        charts = response.context['activity_charts']
        self.assertEqual([[value for _, value in chart['days']] for chart in charts], [[0] * 6 + [1]] * 2)
        self.assertEqual(charts[0]['days'][-1][0].isoformat(), '2026-12-04')

    def test_login_outcomes_owner_only_and_does_not_store_submitted_credentials(self):
        self.assertEqual(self.login(self.client, 'reader@example.test', 'wrong-secret').status_code, 200)
        self.assertEqual(self.login(self.client, 'other@example.test', 'wrong-secret').status_code, 200)
        self.assertEqual(self.login(self.client, self.user.username).status_code, 302)
        self.assertEqual(self.client.get(reverse('control_login_logs')).status_code, 403)
        self.assertEqual(self.client.get(reverse('control_api_status')).status_code, 403)
        self.assertEqual(self.client.get(reverse('control_user_details', args=[self.user.pk])).status_code, 403)

        SiteState.objects.filter(pk=1).update(maintenance=True)
        self.assertEqual(self.login(self.client, self.user.username).status_code, 503)
        admin = Client()
        self.assertEqual(self.login(admin, self.owner.username).status_code, 302)
        response = admin.get(reverse('control_login_logs'), {'q': self.user.username})
        self.assertContains(response, '登录受限')
        self.assertEqual({event.result for event in response.context['events']}, {'failed', 'success', 'blocked'})
        self.assertEqual(set(LoginEvent.objects.values_list('username', flat=True)), {
            '', self.user.username, self.owner.username,
        })

        detail_url = reverse('control_user_details', args=[self.user.pk])
        self.assertContains(admin.get(reverse('site_control')), detail_url)
        ApiCallEvent.objects.create(account_id=self.user.pk, source='private', result='success', duration_ms=21)
        ApiCallEvent.objects.create(account_id=self.owner.pk, source='probe', result='http_error', duration_ms=33)
        with patch('accounts.control.workspace_study_stats', return_value=(12, 360, 3)):
            detail = admin.get(detail_url)
        self.assertContains(detail, 'reader@example.test')
        self.assertContains(detail, '6 分钟')
        self.assertEqual({event.account_id for event in detail.context['login_events']}, {self.user.pk})
        self.assertEqual([event.account_id for event in detail.context['api_events']], [self.user.pk])
        scoped = admin.get(reverse('control_api_status'), {'account': self.user.pk})
        self.assertEqual([event.account_id for event in scoped.context['events']], [self.user.pk])

    @patch('accounts.ai_gateway.build_opener')
    def test_gateway_records_http_results_without_private_model_or_request_content(self, build):
        request = Request('https://example.test/chat?secret=test', data=b'private payload')
        response = BytesIO(b'secret response')
        response.status = 200
        build.return_value.open.return_value = response
        with open_ai_request(request, 2, {'model_id': 'private-model-name'}) as result:
            self.assertEqual(result.read(), b'secret response')
        first = ApiCallEvent.objects.get()
        self.assertEqual((first.source, first.model_label, first.result, first.http_status), ('private', '', 'success', 200))

        build.return_value.open.side_effect = HTTPError(request.full_url, 503, 'upstream-secret', {}, BytesIO())
        with self.assertRaises(HTTPError), open_ai_request(request, 2, {}):
            self.fail('No response expected')
        self.assertTrue(ApiCallEvent.objects.filter(result='http_error', http_status=503).exists())

        build.return_value.open.side_effect = URLError(TimeoutError())
        with self.assertRaises(URLError), open_ai_request(request, 2, {}):
            self.fail('No response expected')
        self.assertTrue(ApiCallEvent.objects.filter(result='timeout', http_status__isnull=True).exists())

        quota_error = SharedQuotaExceeded(request.full_url, 429, 'local quota', {}, BytesIO())
        with patch('accounts.ai_gateway.reserve_shared_use', side_effect=quota_error):
            with self.assertRaises(SharedQuotaExceeded), open_ai_request(request, 2, {'shared_model_id': 1, 'model_id': 'public'}):
                self.fail('No response expected')
        self.assertTrue(ApiCallEvent.objects.filter(result='limited', model_label='public').exists())

        self.login(self.client, self.owner.username)
        listing = self.client.get(reverse('control_api_status'), {'result': 'http_error'})
        self.assertContains(listing, 'HTTP 503')
        for private_value in ('private-model-name', 'upstream-secret', 'private payload', 'secret response'):
            self.assertNotContains(listing, private_value)

    def test_cleanup_deletes_only_records_older_than_retention(self):
        now = timezone.now()
        for model, retention, fields in (
            (ApiCallEvent, API_RETENTION, {'source': 'public', 'result': 'success', 'duration_ms': 12}),
            (LoginEvent, LOGIN_RETENTION, {'username': 'reader', 'result': 'failed'}),
        ):
            expired = model.objects.create(**fields)
            retained = model.objects.create(**fields)
            model.objects.filter(pk=expired.pk).update(created_at=now - retention - timedelta(seconds=1))
            model.objects.filter(pk=retained.pk).update(created_at=now - retention)
        with patch('accounts.activity.timezone.now', return_value=now):
            call_command('prune_activity')
        self.assertEqual(ApiCallEvent.objects.count(), 1)
        self.assertEqual(LoginEvent.objects.count(), 1)
