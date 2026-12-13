from contextlib import nullcontext
from unittest import SkipTest
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

if not getattr(settings, 'SERVER_MODE', False):
    raise SkipTest('Batch account tests require the web settings.')

from .activity import ModelUnavailable
from .ai_gateway import reserve_grant_use
from .models import (
    Account, ApiCallEvent, DesktopSession, IncentiveModel, LoginEvent, SharedModel, SharedUsage,
    SupportMessage, TokenGrantApplication, UserTokenGrant, UserTokenUsage,
)


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=['testserver'])
class BatchUsersTests(TestCase):
    def setUp(self):
        self.users = get_user_model()
        self.owner = self.users.objects.create_superuser(settings.OWNER_USERNAME, password='testowner')
        Account.objects.create(user=self.owner)
        self.client.post(reverse('owner_login'), {'username': self.owner.username, 'password': 'testowner'})
        self.create_url = reverse('control_batch_create')
        self.delete_url = reverse('control_batch_delete')

    def test_create_generates_individual_credentials_and_rolls_back_invalid_rows(self):
        bad = self.client.post(self.create_url, {'rows': 'batch-first\nBATCH-FIRST'})
        self.assertContains(bad, '重复')
        self.assertFalse(self.users.objects.filter(username='batch-first').exists())
        result = self.client.post(self.create_url, {'rows': 'batch-first a@example.test\nbatch-second'})
        self.assertEqual(result.status_code, 200)
        credentials = result.context['credentials']
        self.assertEqual(len({row['password'] for row in credentials}), 2)
        for row in credentials:
            self.assertTrue(self.users.objects.get(username=row['username']).check_password(row['password']))
        self.assertIn('no-store', result.headers['Cache-Control'])

    def test_only_confirmed_selection_is_deleted(self):
        user = self.users.objects.create_user('delete-target')
        account = Account.objects.create(user=user, login_id='login-test')
        other = Account.objects.create(user=self.users.objects.create_user('keep-user'))
        ids = {'account_ids': [account.pk]}
        self.assertEqual(self.client.get(self.delete_url).status_code, 405)
        protected = self.client.post(self.delete_url, {'account_ids': [account.pk, self.owner.pk]})
        self.assertEqual(protected.status_code, 302)
        preview = self.client.post(self.delete_url, ids)
        self.assertContains(preview, '确认删除')
        token = preview.context['confirmation']
        tampered = self.client.post(self.delete_url, {'account_ids': [other.pk], 'confirmation': token})
        self.assertEqual(tampered.status_code, 302)
        other.refresh_from_db()
        self.assertIsNone(other.deleted_at)
        account.refresh_from_db()
        self.assertIsNone(account.deleted_at)
        self.client.post(self.delete_url, {**ids, 'confirmation': token})
        account.refresh_from_db()
        self.assertIsNotNone(account.deleted_at)
        self.assertFalse(account.user.is_active)
        self.assertEqual(account.login_id, '')

    def test_ordinary_account_cannot_manage_users_and_feedback_defaults_private(self):
        account = Account.objects.create(user=self.users.objects.create_user('another-learner', password='learner123'))
        client = Client()
        with patch('accounts.auth.user_workspace', return_value=nullcontext()):
            client.post(reverse('owner_login'), {'username': account.user.username, 'password': 'learner123'})
            self.assertEqual(client.post(self.create_url, {'rows': 'blocked-user'}).status_code, 403)
            self.assertEqual(client.post(self.delete_url, {'account_ids': [account.pk]}).status_code, 403)
            endpoint = reverse('words:api_user_messages_post')
            for item in (
                {'body': '默认私密'},
                {'body': '字符串不是同意', 'is_public': 'false'},
                {'body': '邮箱求助', 'category': SupportMessage.Category.EMAIL_ACCESS, 'is_public': True},
            ):
                self.assertEqual(client.post(endpoint, item, content_type='application/json').status_code, 200)
        self.assertEqual(SupportMessage.objects.filter(account=account, is_public=False).count(), 3)

    def test_deleted_accounts_are_excluded_from_grants_feedback_and_activity(self):
        current = Account.objects.create(user=self.users.objects.create_user('keep-account'))
        deleted = Account.objects.create(user=self.users.objects.create_user('deleted-legacy'),
                                         deleted_at=timezone.now())
        incentive = IncentiveModel.objects.create(name='model', model_id='model')
        for account in (current, deleted):
            UserTokenGrant.objects.create(account=account, incentive_model=incentive)
            TokenGrantApplication.objects.create(account=account)
            LoginEvent.objects.create(account=account, username=account.user.username, result='success')
            ApiCallEvent.objects.create(account=account, source='grant', result='success', duration_ms=1)
        UserTokenGrant.objects.create(account=current, incentive_model=incentive)
        UserTokenGrant.objects.create(account=current, enabled=False)
        UserTokenGrant.objects.create(account=current)
        visible = SupportMessage.objects.create(account=current, is_public=True, body='Current public message')
        hidden = SupportMessage.objects.create(account=deleted, is_public=True, body='Former public message')
        SupportMessage.objects.create(account=deleted, resolved_at=timezone.now(), body='Former resolved message')
        LoginEvent.objects.create(result='failed')

        dashboard = self.client.get(reverse('site_control')).context
        self.assertEqual(dashboard['total_grant_users_count'], 1)
        self.assertEqual(dashboard['total_active_grants_count'], 3)
        self.assertEqual(dashboard['incentive_models'][0].grant_count, 1)
        self.assertEqual(dashboard['pending_feedback'], 1)
        self.assertEqual(dashboard['pending_total'], 2)
        self.assertEqual([app.account_id for app in dashboard['pending_grant_applications']], [current.pk])
        self.assertEqual(list(self.client.get(reverse('control_feedback')).context['feedback']), [visible])
        self.assertEqual(list(self.client.get(reverse('control_feedback'), {'status': 'resolved'}).context['feedback']), [])
        self.assertEqual(self.client.post(reverse('control_feedback_status', args=[hidden.pk]), {'operation': 'resolve'}).status_code, 404)
        self.assertEqual(self.client.get(reverse('control_login_logs')).context['summary']['total'], 3)
        self.assertEqual(self.client.get(reverse('control_api_status')).context['summary']['total'], 1)
        web_messages = self.client.get(reverse('words:api_user_messages')).json()['public_messages']
        self.assertEqual([entry['id'] for entry in web_messages], [visible.pk])
        auth = self.client.post(reverse('desktop_api_login'), {'username': self.owner.username, 'password': 'testowner'},
                                content_type='application/json').json()
        desktop_messages = self.client.get(reverse('desktop_api_messages'), HTTP_AUTHORIZATION='Bearer ' + auth['token'])
        self.assertEqual([entry['id'] for entry in desktop_messages.json()['public_messages']], [visible.pk])
        with patch('accounts.ai_gateway.learner_id', return_value=deleted.pk), self.assertRaises(ModelUnavailable):
            reserve_grant_use(deleted.token_grants.get().pk, 'https://example.test/v1/chat/completions')

    def test_single_and_batch_delete_revoke_related_grants_and_block_late_requests(self):
        for batch in (False, True):
            with self.subTest(batch=batch):
                user = self.users.objects.create_user(f'remove-user-{batch}')
                account = Account.objects.create(user=user)
                session = DesktopSession.objects.create(account=account, jti=f'session-{batch}')
                shared = SharedModel.objects.create(name=f'shared-{batch}')
                shared_usage = SharedUsage.objects.create(model=shared, user=user, day=timezone.localdate(), count=5)
                grant = UserTokenGrant.objects.create(account=account, shared_model=shared, encrypted_key='stored')
                usage = UserTokenUsage.objects.create(grant=grant, day=timezone.localdate(), count=2)
                TokenGrantApplication.objects.create(account=account)
                if batch:
                    ids = {'account_ids': [account.pk]}
                    preview = self.client.post(self.delete_url, ids)
                    self.assertEqual(self.client.post(self.delete_url, {**ids, 'confirmation': preview.context['confirmation']}).status_code, 302)
                else:
                    action = reverse('control_action', args=['users', account.pk])
                    self.assertEqual(self.client.post(action, {'operation': 'delete'}).status_code, 302)
                self.assertFalse(account.token_grants.exists())
                self.assertFalse(account.grant_applications.exists())
                self.assertFalse(UserTokenUsage.objects.filter(pk=usage.pk).exists())
                self.assertTrue(SharedUsage.objects.filter(pk=shared_usage.pk, count=5).exists())
                session.refresh_from_db()
                self.assertIsNotNone(session.revoked_at)
                self.assertEqual(self.client.post(reverse('control_user_token', args=[account.pk]),
                                                  {'operation': 'save'}).status_code, 404)
                with patch('accounts.desktop_api._authenticate_desktop_request', return_value=(account, session, None)):
                    for view in ('desktop_api_token_grant', 'desktop_api_messages_post'):
                        self.assertEqual(self.client.post(reverse(view), {'body': 'late'}, content_type='application/json').status_code, 401)
