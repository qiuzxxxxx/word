import io
import json
import re
import sqlite3
from contextlib import closing, nullcontext, redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import SkipTest
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

if not getattr(settings, 'SERVER_MODE', False):
    raise SkipTest('Web account tests require the web settings.')

from .models import (
    Account, AccountEmailCode, Announcement, EmailCode, IncentiveModel, SharedModel, SharedUsage,
    SiteState, SupportMessage, TokenGrantApplication, UserTokenGrant, UserTokenUsage,
)
from .registration import code_digest
from .workspaces import workspace_path
from . import leaderboard as board


@override_settings(
    SECURE_SSL_REDIRECT=False,
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'leaderboard-tests'}},
)
class LeaderboardTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        data_dir = override_settings(DATA_DIR=Path(temp.name))
        data_dir.enable()
        self.addCleanup(data_dir.disable)
        workspace = patch('accounts.auth.user_workspace', side_effect=lambda *args: nullcontext())
        workspace.start()
        self.addCleanup(workspace.stop)

        cache.clear()
        self.site = SiteState.objects.create(pk=1)
        self.url = reverse('leaderboard')
        self.admin_url = reverse('control_new', args=['leaderboard'])

    def account(self, username, **values):
        user = get_user_model().objects.create_user(username, password='initial123')
        return Account.objects.create(user=user, **values)

    def login(self, username, client=None):
        client = client or self.client
        response = client.post(reverse('owner_login'), {'username': username, 'password': 'initial123'})
        self.assertEqual(response.status_code, 302)
        return client

    def records(self, account, entries):
        path = workspace_path(account.pk)
        path.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute('CREATE TABLE words_studyrecord (word_id integer, created_at text, action text, is_imported integer default 0)')
            connection.executemany('INSERT INTO words_studyrecord (word_id, created_at, action) VALUES (?, ?, ?)', entries)
            connection.execute('CREATE TABLE words_dailycheckin (date text, study_duration integer)')
            connection.executemany('INSERT INTO words_dailycheckin VALUES (?, ?)', [
                ('2026-11-22', 1000), ('2026-11-23', 120), ('2026-11-25', 90), ('2026-11-26', 1000),
            ])
            connection.execute('CREATE TABLE words_studyprogress (learned_date text, status text)')
            connection.executemany('INSERT INTO words_studyprogress VALUES (?, ?)', [
                ('2026-11-23', 'learning'), ('2026-11-25', 'mastered'),
                ('2026-11-25', 'new'), ('2026-11-26', 'mastered'),
            ])

    @patch('accounts.leaderboard.timezone.localdate', return_value=date(2026, 11, 25))
    def test_opt_in_periods_distinct_words_and_immediate_withdrawal(self, _localdate):
        learner = self.account('weekly_learner')
        peer = self.account('weekly_peer', leaderboard_opt_in=True)
        hidden = self.account('weekly_hidden')
        deleted = self.account('weekly_deleted', leaderboard_opt_in=True, deleted_at=timezone.now())
        banned = self.account('weekly_banned', leaderboard_opt_in=True)
        banned.user.is_active = False
        banned.user.save(update_fields=['is_active'])
        activity = [
            (1, '2026-11-22 15:59:59.999999', 'known'),  # Before Monday in Shanghai.
            (2, '2026-11-22 16:00:00', 'known'),
            (2, '2026-11-24 16:00:00', 'spelling_ok'),
            (3, '2026-11-25 08:00:00', 'unknown'),
            (4, '2026-11-25 08:01:00', 'skip'),
            (5, '2026-11-25 16:00:00', 'known'),  # Tomorrow in Shanghai.
        ]
        for account in (learner, peer, hidden, deleted, banned):
            self.records(account, activity)
        with closing(sqlite3.connect(workspace_path(learner.pk))) as connection, connection:
            connection.execute('INSERT INTO words_studyrecord VALUES (?, ?, ?, 1)',
                               (6, '2026-11-25 08:02:00', 'known'))

        self.login(learner.user.username)
        viewer = self.login(hidden.user.username, Client())
        before = viewer.get(self.url)
        self.assertEqual([row['username'] for row in before.context['rows']], [peer.user.username])
        self.assertIsNone(before.context['rows'][0]['study_seconds'])
        self.assertRedirects(
            self.client.post(self.url, {'action': 'join'}), f'{self.url}?period=week', fetch_redirect_response=False,
        )
        week = self.client.get(self.url)
        self.assertEqual([(row['rank'], row['score']) for row in week.context['rows']], [(1, 2), (1, 2)])
        self.assertEqual(week.context['own_row']['username'], learner.user.username)
        self.assertEqual(week.context['own_row']['study_seconds'], 210)
        self.assertEqual(week.context['own_row']['new_words'], 2)
        day = self.client.get(self.url, {'period': 'today'})
        self.assertEqual(day.context['first_day'], date(2026, 11, 25))
        self.assertEqual(day.context['own_row']['score'], 2)
        self.assertEqual(day.context['own_row']['study_seconds'], 90)
        self.assertEqual(day.context['own_row']['new_words'], 1)

        self.client.post(self.url, {'action': 'hide_details'})
        hidden_details = viewer.get(self.url)
        self.assertIsNone(next(row for row in hidden_details.context['rows']
                               if row['account_id'] == learner.pk)['study_seconds'])
        self.client.post(self.url, {'action': 'share_details'})
        reopened = self.client.get(self.url)
        self.assertEqual(reopened.context['own_row']['study_seconds'], 210)

        self.client.post(self.url, {'action': 'leave'})
        after = viewer.get(self.url)
        self.assertEqual([row['username'] for row in after.context['rows']], [peer.user.username])

    def test_owner_switch_permissions_and_leaving_when_closed(self):
        owner = get_user_model().objects.create_superuser(settings.OWNER_USERNAME, password='initial123')
        learner = self.account('rank_learner', leaderboard_opt_in=True)
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.login(learner.user.username)
        self.assertEqual(self.client.post(self.admin_url, {}).status_code, 403)

        admin = self.login(owner.username, Client())
        self.assertEqual(admin.get(self.admin_url).status_code, 200)
        self.assertEqual(admin.post(self.admin_url, {}).status_code, 302)
        self.site.refresh_from_db()
        self.assertFalse(self.site.leaderboard_enabled)
        closed = self.client.get(self.url)
        self.assertFalse(closed.context['enabled'])
        self.assertNotIn('rows', closed.context)
        self.assertTrue(closed.context['joined'])

        self.client.post(self.url, {'action': 'leave'})
        self.client.post(self.url, {'action': 'join'})
        learner.refresh_from_db()
        self.assertFalse(learner.leaderboard_opt_in)

    @patch('accounts.leaderboard.timezone.localdate', return_value=date(2026, 11, 25))
    def test_ranked_badges_use_the_account_workspace_and_refresh_after_revision_changes(self, _localdate):
        peer = self.account('daily_peer', leaderboard_opt_in=True, leaderboard_share_details=False)
        unlisted = self.account('daily_unlisted')
        self.records(peer, [(1, '2026-11-25 03:04:00', 'known')])
        self.records(unlisted, [(1, '2026-11-25 03:04:00', 'known')])
        for account, key, name in [(peer, 'words_100', '初窥门径'), (unlisted, 'streak_3', '三日坚持')]:
            with closing(sqlite3.connect(workspace_path(account.pk))) as connection, connection:
                connection.execute('CREATE TABLE words_usersettings (id integer, worn_achievement_key text)')
                connection.execute('INSERT INTO words_usersettings VALUES (1, ?)', (key,))
                connection.execute('CREATE TABLE words_achievement (id integer, key text, name text, icon text, is_active integer)')
                connection.execute('INSERT INTO words_achievement VALUES (1, ?, ?, ?, 1)', (key, name, 'ph-medal'))
                connection.execute('CREATE TABLE words_userachievement (user_id integer, achievement_id integer, unlocked_at text)')
                connection.execute('INSERT INTO words_userachievement VALUES (?, 1, ?)', (account.pk, '2026-11-25 03:04'))

        viewer = self.login(unlisted.user.username)
        with patch('accounts.leaderboard._leaderboard_badge', wraps=board._leaderboard_badge) as read_badge:
            response = viewer.get(self.url)
            self.assertContains(response, '初窥门径')
            self.assertNotContains(response, '三日坚持')
            self.assertNotContains(response, '2026-11-25 03:04')
            self.assertIsNone(response.context['rows'][0]['study_seconds'])
            self.assertContains(viewer.get(self.url), '初窥门径')
            self.assertEqual(read_badge.call_count, 1)

            with closing(sqlite3.connect(workspace_path(peer.pk))) as connection, connection:
                connection.execute("UPDATE words_usersettings SET worn_achievement_key = ''")
            Account.objects.filter(pk=peer.pk).update(worn_achievement_revision=1)
            self.assertNotContains(viewer.get(self.url), '初窥门径')
            self.assertNotContains(viewer.get(self.url), '初窥门径')
            self.assertEqual(read_badge.call_count, 2)

    def test_control_overview_status_filter_and_quota_usage(self):
        owner = get_user_model().objects.create_superuser(settings.OWNER_USERNAME, password='initial123')
        learner = self.account('active_learner', leaderboard_opt_in=True)
        banned = self.account('banned_learner')
        banned.user.is_active = False
        banned.user.save(update_fields=['is_active'])
        self.login(learner.user.username, Client())
        self.login(owner.username)

        model = SharedModel.objects.create(name='Public model', model_id='example')
        today = timezone.localdate()
        for age, count in ((0, 2), (6, 3), (7, 11)):
            SharedUsage.objects.create(model=model, user=learner.user, day=today - timedelta(days=age), count=count)

        response = self.client.get(reverse('site_control'), {'status': 'banned'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['overview'], {'total': 2, 'active': 1, 'banned': 1, 'recent': 1})
        self.assertEqual(response.context['leaderboard_participants'], 1)
        self.assertEqual(list(response.context['accounts']), [banned])
        [tracked_model] = response.context['shared_models']
        self.assertEqual((tracked_model.today_count, tracked_model.week_count), (2, 5))

        # 验证工程化看板指标与专属 Token 筛选器
        inc_model = IncentiveModel.objects.create(name='Incentive Model', model_id='inc-chat')
        UserTokenGrant.objects.create(account=learner, incentive_model=inc_model, name='Grant for Learner')
        TokenGrantApplication.objects.create(account=banned, reason='Need more tokens')

        res_full = self.client.get(reverse('site_control'))
        self.assertEqual(res_full.status_code, 200)
        self.assertEqual(res_full.context['active_rate'], 50)
        self.assertEqual(res_full.context['total_grant_users_count'], 1)
        self.assertEqual(res_full.context['total_active_grants_count'], 1)
        self.assertEqual(res_full.context['pending_grant_applications_count'], 1)
        self.assertContains(res_full, '<h1>站点管理</h1>', html=True)
        self.assertContains(res_full, '专属激励 API 池')
        self.assertContains(res_full, '公共 AI 模型网关')
        self.assertContains(res_full, '待审核专属Token申请')

        # 筛选待审核申请
        res_pending = self.client.get(reverse('site_control'), {'status': 'pending_grant'})
        self.assertEqual(list(res_pending.context['accounts']), [banned])

        # 筛选已配置专属 Token 的用户
        res_granted = self.client.get(reverse('site_control'), {'status': 'has_grant'})
        self.assertEqual(list(res_granted.context['accounts']), [learner])


@override_settings(LOCAL_WEB=True, WORD_EMAIL_FROM='no-reply@example.test',
                   EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', SECURE_SSL_REDIRECT=False)
class ProfileTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(settings.OWNER_USERNAME, password='initial123')
        self.account = Account.objects.create(user=self.user)
        self.profile_url = reverse('account_profile')
        self.email_url = reverse('account_email')
        self.password_url = reverse('account_password')
        self.login(self.client, self.user.username)

    def login(self, client, identifier, password='initial123'):
        return client.post(reverse('owner_login'), {'username': identifier, 'password': password})

    def set_email(self, email):
        self.account.email = self.user.email = email
        self.account.save(update_fields=['email'])
        self.user.save(update_fields=['email'])

    def send_code(self, action, recipient, **data):
        with redirect_stdout(io.StringIO()):
            response = self.client.post(self.email_url, {'action': action, **data})
        self.assertRedirects(response, self.email_url, fetch_redirect_response=False)
        self.assertEqual(mail.outbox[-1].to, [recipient])
        return re.search(r'\b[0-9]{6}\b', mail.outbox[-1].body).group()

    def test_bind_email_and_use_it_to_log_in(self):
        self.assertContains(self.client.get(self.profile_url), '未绑定')
        self.assertContains(self.client.get(self.email_url), '向新邮箱发送验证码')
        email = 'bound@example.test'
        code = self.send_code('send_new', email, email=email.upper())
        wrong_address = self.client.post(self.email_url, {'action': 'verify_new', 'email': 'other@example.test', 'code': code})
        self.assertContains(wrong_address, '验证码错误')
        response = self.client.post(self.email_url, {'action': 'verify_new', 'email': email, 'code': code}, follow=True)
        self.assertContains(response, '邮箱绑定成功')
        self.account.refresh_from_db()
        self.user.refresh_from_db()
        self.assertEqual(self.account.email, email)
        self.assertEqual(self.user.email, email)
        self.assertFalse(AccountEmailCode.objects.exists())
        self.assertRedirects(self.login(Client(), email), '/', fetch_redirect_response=False)
        with redirect_stdout(io.StringIO()):
            response = Client().post(reverse('password_reset'), {'action': 'send', 'email': email})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mail.outbox[-1].to, [email])
        self.assertIn('重置密码', mail.outbox[-1].subject)

    def test_change_requires_old_then_new_and_replaces_email_login(self):
        old_email = 'old@example.test'
        new_email = 'new@example.test'
        self.set_email(old_email)
        bypass = self.client.post(self.email_url, {'action': 'send_new', 'email': new_email})
        self.assertContains(bypass, '请重新验证旧邮箱')
        self.assertFalse(AccountEmailCode.objects.exists())
        old_code = self.send_code('send_old', old_email)
        other_user = get_user_model().objects.create_user(username='another')
        Account.objects.create(user=other_user, email='used@example.test')
        self.assertRedirects(self.client.post(self.email_url, {'action': 'verify_old', 'code': old_code}),
                             self.email_url, fetch_redirect_response=False)
        duplicate = self.client.post(self.email_url, {'action': 'send_new', 'email': 'USED@example.test'})
        self.assertContains(duplicate, '该邮箱已被其他账号使用')
        new_code = self.send_code('send_new', new_email, email=new_email)
        self.account.refresh_from_db()
        self.assertEqual(self.account.email, old_email)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.email_url, {'action': 'verify_new', 'email': new_email, 'code': new_code}, follow=True)
        self.assertContains(response, '邮箱换绑成功')
        self.assertEqual(mail.outbox[-1].to, [old_email])
        self.assertIn('绑定邮箱已更换', mail.outbox[-1].subject)
        self.assertNotIn(new_email, mail.outbox[-1].body)
        self.assertEqual(self.login(Client(), old_email).status_code, 200)
        self.assertRedirects(self.login(Client(), new_email), '/', fetch_redirect_response=False)

    def test_expired_old_verification_blocks_valid_new_code(self):
        old_email = 'old@example.test'
        new_email = 'new@example.test'
        self.set_email(old_email)
        old_code = self.send_code('send_old', old_email)
        self.client.post(self.email_url, {'action': 'verify_old', 'code': old_code})
        new_code = self.send_code('send_new', new_email, email=new_email)
        AccountEmailCode.objects.filter(purpose=AccountEmailCode.Purpose.OLD).update(
            expires_at=timezone.now() - timedelta(seconds=1),
        )
        response = self.client.post(self.email_url, {'action': 'verify_new', 'email': new_email, 'code': new_code})
        self.assertContains(response, '请重新验证旧邮箱')
        self.account.refresh_from_db()
        self.assertEqual(self.account.email, old_email)

    def test_new_login_cannot_continue_a_previous_logins_verification(self):
        self.set_email('old@example.test')
        old_code = self.send_code('send_old', self.account.email)
        self.client.post(self.email_url, {'action': 'verify_old', 'code': old_code})
        next_client = Client()
        self.assertRedirects(self.login(next_client, self.user.username), '/', fetch_redirect_response=False)
        self.assertContains(next_client.get(self.email_url), '向旧邮箱发送验证码')
        self.assertEqual(self.client.get(self.email_url).status_code, 302)

    def test_attempt_limit_and_resend_cooldown(self):
        email = 'bound@example.test'
        code = self.send_code('send_new', email, email=email)
        resend = self.client.post(self.email_url, {'action': 'send_new', 'email': email})
        self.assertContains(resend, '请在 60 秒后重发')
        wrong = '000000' if code != '000000' else '000001'
        for _ in range(5):
            self.client.post(self.email_url, {'action': 'verify_new', 'email': email, 'code': wrong})
        response = self.client.post(self.email_url, {'action': 'verify_new', 'email': email, 'code': code})
        self.assertContains(response, '达到尝试上限')
        self.account.refresh_from_db()
        self.assertIsNone(self.account.email)

    def test_change_password_without_email_and_keep_current_session(self):
        data = {'old_password': 'wrong', 'new_password1': 'changed456', 'new_password2': 'changed456'}
        self.assertContains(self.client.post(self.password_url, data), '当前密码不正确')
        data['old_password'] = 'initial123'
        data['new_password2'] = 'different'
        self.assertContains(self.client.post(self.password_url, data), '两次输入的新密码不一致')
        data['new_password1'] = data['new_password2'] = 'short'
        self.assertContains(self.client.post(self.password_url, data), '密码长度必须在 6 至 12 位之间')
        data['new_password1'] = data['new_password2'] = 'changed456'
        response = self.client.post(self.password_url, data, follow=True)
        self.assertContains(response, '密码已修改')
        self.assertContains(self.client.get(self.profile_url), self.user.username)
        self.assertEqual(self.login(Client(), self.user.username).status_code, 200)
        self.assertRedirects(self.login(Client(), self.user.username, 'changed456'), '/', fetch_redirect_response=False)

    def test_account_pages_require_login_and_protect_post(self):
        for url in (self.profile_url, self.email_url, self.password_url, reverse('account_feedback')):
            self.assertRedirects(Client().get(url), f'{reverse("owner_login")}?next={url}',
                                 fetch_redirect_response=False)
        self.client.handler.enforce_csrf_checks = True
        self.assertEqual(self.client.post(self.email_url, {'action': 'send_new', 'email': 'new@example.test'}).status_code, 403)

    def test_password_change_notifies_bound_email_and_survives_delivery_failure(self):
        self.set_email('bound@example.test')
        change = {'old_password': 'initial123', 'new_password1': 'changed456', 'new_password2': 'changed456'}
        with self.captureOnCommitCallbacks(execute=True):
            self.assertRedirects(self.client.post(self.password_url, change), self.profile_url, fetch_redirect_response=False)
        self.assertEqual(mail.outbox[-1].to, [self.account.email])
        self.assertIn('登录密码已修改', mail.outbox[-1].subject)
        self.assertNotIn('changed456', mail.outbox[-1].body)

        change = {'old_password': 'changed456', 'new_password1': 'another789', 'new_password2': 'another789'}
        with patch('accounts.registration.send_email', side_effect=OSError), self.assertLogs('accounts.registration'):
            with self.captureOnCommitCallbacks(execute=True):
                self.assertRedirects(self.client.post(self.password_url, change), self.profile_url, fetch_redirect_response=False)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('another789'))

    def test_feedback_from_email_help_is_visible_only_to_administrator(self):
        self.set_email('unreachable@example.test')
        feedback_url = reverse('account_feedback')
        inbox_url = reverse('control_feedback')
        self.assertContains(self.client.get(self.email_url), '无法访问？跟管理员留言')
        self.assertContains(self.client.get(self.profile_url), '联系管理员')
        self.assertContains(self.client.get(self.profile_url), 'id="account-privacy"')

        learner = get_user_model().objects.create_user('support-learner', password='initial123')
        learner_account = Account.objects.create(user=learner)
        learner_client = Client()
        with patch('accounts.auth.user_workspace', side_effect=lambda *_: nullcontext()):
            self.login(learner_client, learner.username)
            form = learner_client.get(f'{feedback_url}?category=email-access').context['form']
            self.assertEqual(form['category'].value(), SupportMessage.Category.EMAIL_ACCESS)
            data = {'category': 'email-access', 'body': '旧邮箱无法使用 <标签>', 'contact': 'reachable@example.test'}
            self.assertContains(learner_client.post(feedback_url, {**data, 'contact': ''}), '这个字段是必填项')
            self.assertRedirects(learner_client.post(feedback_url, data), self.profile_url, fetch_redirect_response=False)
            self.assertContains(learner_client.get(self.profile_url), '留言已提交')
            learner_client.post(feedback_url, data)
            entry = SupportMessage.objects.get(account=learner_account)
            status_url = reverse('control_feedback_status', args=[entry.pk])
            self.assertEqual(learner_client.get(inbox_url).status_code, 403)
            self.assertEqual(learner_client.post(status_url, {'operation': 'resolve'}).status_code, 403)

        inbox = self.client.get(inbox_url)
        self.assertContains(inbox, learner.username)
        self.assertContains(inbox, data['contact'])
        self.assertContains(inbox, '旧邮箱无法使用 &lt;标签&gt;')
        self.assertNotContains(inbox, data['body'])
        self.assertEqual(self.client.get(status_url).status_code, 405)
        self.assertRedirects(self.client.post(status_url, {'operation': 'resolve'}), inbox_url, fetch_redirect_response=False)
        self.assertNotContains(self.client.get(inbox_url), data['contact'])
        self.assertContains(self.client.get(f'{inbox_url}?status=resolved'), data['contact'])
        self.client.post(status_url, {'operation': 'reopen'})
        self.assertContains(self.client.get(inbox_url), data['contact'])

    def test_existing_accounts_show_announcements_once_per_successful_login(self):
        popup_url = reverse('next_login_popup')
        Announcement.objects.create(title='本站公告', body='测试公告。')
        first = self.client.get(self.profile_url)
        self.assertContains(first, 'id="webLoginPopups"')
        self.assertContains(first, 'privacy-mask hidden')
        self.assertNotContains(first, 'id="webUsageGuide"')
        self.assertEqual(self.client.post(popup_url).json()['popup'], 'announcement')
        self.assertEqual(self.client.post(popup_url).json()['popup'], '')
        self.assertNotContains(self.client.get('/'), 'id="webLoginPopups"')
        self.assertContains(self.client.get('/'), 'id="topAnnouncementBtn"')

        self.assertEqual(self.login(self.client, self.user.username, 'incorrect').status_code, 200)
        self.assertEqual(self.client.post(popup_url).json()['popup'], '')
        self.assertEqual(self.login(self.client, self.user.username).status_code, 302)
        self.assertContains(self.client.get(reverse('site_control')), 'id="webLoginPopups"')
        self.assertEqual(self.client.post(popup_url).json()['popup'], 'announcement')

    def test_login_without_published_announcement_does_not_create_a_popup(self):
        popup_url = reverse('next_login_popup')
        announcement = Announcement.objects.create(title='草稿', body='仅草稿。', published=False)
        self.assertNotContains(self.client.get('/'), 'id="announcementModal"')
        self.assertEqual(self.client.post(popup_url).json()['popup'], '')
        Announcement.objects.filter(pk=announcement.pk).update(published=True)
        self.assertEqual(self.client.post(popup_url).json()['popup'], '')
        self.assertEqual(self.login(self.client, self.user.username).status_code, 302)
        self.assertEqual(self.client.post(popup_url).json()['popup'], 'announcement')

    def test_registered_account_receives_agreement_and_guide_only_once(self):
        email = 'welcome@example.test'
        code = '123456'
        now = timezone.now()
        EmailCode.objects.create(email=email, digest=code_digest(email, code), sent_at=now,
                                 expires_at=now + timedelta(minutes=10))
        Announcement.objects.create(title='本站公告', body='测试公告。')
        new_client = Client()
        signup = new_client.post(reverse('register'), {
            'email': email, 'code': code, 'username': 'new-learner', 'password': 'initial123',
            'password_confirm': 'initial123', 'agree_privacy': 'on', 'privacy_version': settings.PRIVACY_VERSION,
        })
        self.assertRedirects(signup, reverse('owner_login'), fetch_redirect_response=False)
        popup_url = reverse('next_login_popup')
        self.assertEqual(new_client.post(popup_url).status_code, 401)
        with patch('accounts.auth.user_workspace', side_effect=lambda *_: nullcontext()):
            self.assertEqual(self.login(new_client, email).status_code, 302)
            self.assertContains(new_client.get(self.email_url), 'id="webUsageGuide"')
            self.assertEqual(new_client.get(popup_url).status_code, 405)
            self.assertEqual(new_client.post(popup_url).json()['popup'], 'agreement')
            self.assertContains(new_client.get(self.profile_url), 'id="webUsageGuide"')
            self.assertEqual(new_client.post(popup_url).json()['popup'], 'guide')
            self.assertNotContains(new_client.get(self.profile_url), 'id="webUsageGuide"')
            self.assertEqual(new_client.post(popup_url).json()['popup'], 'announcement')
            self.assertEqual(new_client.post(popup_url).json()['popup'], '')
            self.assertEqual(new_client.post(reverse('owner_logout')).status_code, 302)
            self.assertEqual(self.login(new_client, email).status_code, 302)
            self.assertEqual(new_client.post(popup_url).json()['popup'], 'announcement')

    def test_deleted_account_email_can_register_and_login_as_new_account(self):
        email = 'reused@example.test'
        old_user = get_user_model().objects.create_user('former_reader', email=email, password='initial123')
        old_account = Account.objects.create(user=old_user, email=email)
        old_client = Client()
        self.assertEqual(self.login(old_client, email).status_code, 302)
        now = timezone.now()
        EmailCode.objects.create(
            email=email, digest=code_digest(email, '834659', purpose='reset'), sent_at=now,
            expires_at=now + timedelta(minutes=5),
        )
        self.assertEqual(self.client.post(
            reverse('control_action', args=['users', old_account.pk]), {'operation': 'delete'},
        ).status_code, 302)
        self.assertFalse(EmailCode.objects.filter(email=email).exists())
        old_account.refresh_from_db()
        self.assertIsNotNone(old_account.deleted_at)
        self.assertEqual(old_account.email, email)
        self.assertEqual(old_account.login_id, '')
        self.assertEqual(old_client.get(reverse('account_profile')).status_code, 302)

        new_client = Client()
        with patch('accounts.registration.send_verification') as send:
            self.assertEqual(new_client.post(reverse('register'), {'action': 'send', 'email': email}).status_code, 200)
        sent_email, code = send.call_args.args
        self.assertEqual(sent_email, email)
        signup = new_client.post(reverse('register'), {
            'email': email, 'code': code, 'username': 'replacement_reader',
            'password': 'another123', 'password_confirm': 'another123',
            'agree_privacy': 'on', 'privacy_version': settings.PRIVACY_VERSION,
        })
        self.assertRedirects(signup, reverse('owner_login'), fetch_redirect_response=False)
        new_account = Account.objects.get(email=email, deleted_at__isnull=True)
        self.assertNotEqual(new_account.pk, old_account.pk)
        self.assertEqual(self.login(Client(), old_user.username).status_code, 200)
        self.assertEqual(self.login(Client(), email, 'another123').status_code, 302)
        with patch('accounts.registration.send_verification') as send:
            self.assertEqual(Client().post(reverse('register'), {'action': 'send', 'email': email}).status_code, 200)
            send.assert_not_called()


@override_settings(SECURE_SSL_REDIRECT=False)
class UserTokenGrantTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        data_dir = override_settings(DATA_DIR=Path(temp.name))
        data_dir.enable()
        self.addCleanup(data_dir.disable)
        workspace = patch('accounts.auth.user_workspace', side_effect=lambda *args: nullcontext())
        workspace.start()
        self.addCleanup(workspace.stop)

        SiteState.objects.create(pk=1)
        self.owner_user = get_user_model().objects.create_superuser(
            settings.OWNER_USERNAME, password='initial123'
        )
        self.owner_account = Account.objects.create(user=self.owner_user)

        self.normal_user = get_user_model().objects.create_user('active_user', email='active@example.test', password='initial123')
        self.normal_account = Account.objects.create(user=self.normal_user, email='active@example.test')

        from words.secret_vault import encrypt
        self.shared_model = SharedModel.objects.create(
            name='公共模型A',
            model_id='deepseek-chat',
            endpoint='https://api.deepseek.com/chat/completions',
            encrypted_key=encrypt('sk-shared-key-123'),
            enabled=True,
            per_user_daily=20,
            daily_total=100,
        )

    def login_owner(self, client=None):
        client = client or self.client
        res = client.post(reverse('owner_login'), {'username': settings.OWNER_USERNAME, 'password': 'initial123'})
        self.assertEqual(res.status_code, 302)
        return client

    def login_user(self, client=None):
        client = client or Client()
        res = client.post(reverse('owner_login'), {'username': 'active_user', 'password': 'initial123'})
        self.assertEqual(res.status_code, 302)
        return client

    def test_user_token_get_permission_and_content(self):
        url = reverse('control_user_token', args=[self.normal_account.pk])
        # Unauthenticated / non-owner
        self.assertEqual(self.client.get(url).status_code, 302)
        user_client = self.login_user()
        self.assertEqual(user_client.get(url).status_code, 403)

        # Owner gets 200 with JSON
        self.login_owner()
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data['user']['username'], 'active_user')
        self.assertEqual(len(data['grants']), 0)
        self.assertEqual(len(data['shared_models']), 1)
        self.assertEqual(data['shared_models'][0]['name'], '公共模型A')
        self.assertIn('如发现用技术手段获取apikey将其用于其他将永久封禁用户', data['warning_text'])

    def test_user_token_save_preset_and_custom(self):
        self.login_owner()
        url = reverse('control_user_token', args=[self.normal_account.pk])

        # 1. Preset from shared model
        save_preset = self.client.post(url, json.dumps({
            'operation': 'save',
            'mode': 'preset',
            'shared_model_id': self.shared_model.pk,
            'daily_limit': 60,
            'enabled': True,
        }), content_type='application/json')
        self.assertEqual(save_preset.status_code, 200)
        grant = UserTokenGrant.objects.get(account=self.normal_account)
        self.assertEqual(grant.shared_model, self.shared_model)
        self.assertEqual(grant.daily_limit, 60)
        self.assertEqual(grant.enabled, True)

        # 2. Custom API Key
        save_custom = self.client.post(url, json.dumps({
            'operation': 'save',
            'grant_id': grant.pk,
            'mode': 'custom',
            'name': '专属DeepSeek',
            'model_id': 'deepseek-coder',
            'endpoint': 'https://api.deepseek.com/chat/completions',
            'secret': 'sk-custom-secret-key-456',
            'daily_limit': 80,
            'enabled': True,
        }), content_type='application/json')
        self.assertEqual(save_custom.status_code, 200)
        grant.refresh_from_db()
        self.assertIsNone(grant.shared_model)
        self.assertEqual(grant.name, '专属DeepSeek')
        self.assertEqual(grant.model_id, 'deepseek-coder')
        self.assertEqual(grant.daily_limit, 80)
        from words.secret_vault import decrypt
        self.assertEqual(decrypt(grant.encrypted_key), 'sk-custom-secret-key-456')

        # 3. Toggle
        toggle_res = self.client.post(url, json.dumps({
            'operation': 'toggle',
            'grant_id': grant.pk,
        }), content_type='application/json')
        self.assertEqual(toggle_res.status_code, 200)
        grant.refresh_from_db()
        self.assertFalse(grant.enabled)

        # 4. Delete
        del_res = self.client.post(url, json.dumps({
            'operation': 'delete',
            'grant_id': grant.pk,
        }), content_type='application/json')
        self.assertEqual(del_res.status_code, 200)
        self.assertFalse(UserTokenGrant.objects.filter(pk=grant.pk).exists())

    def test_reserve_grant_use_daily_limit(self):
        from accounts.ai_gateway import reserve_grant_use
        from accounts.activity import SharedQuotaExceeded
        from words.secret_vault import encrypt

        grant = UserTokenGrant.objects.create(
            account=self.normal_account,
            name='限额测试',
            model_id='deepseek-chat',
            endpoint='https://api.deepseek.com/chat/completions',
            encrypted_key=encrypt('sk-test-limit'),
            daily_limit=2,
            enabled=True,
        )

        with patch('accounts.ai_gateway.learner_id', return_value=self.normal_user.pk):
            # Call 1: ok
            key1 = reserve_grant_use(grant.pk, grant.endpoint)
            self.assertEqual(key1, 'sk-test-limit')

            # Call 2: ok
            key2 = reserve_grant_use(grant.pk, grant.endpoint)
            self.assertEqual(key2, 'sk-test-limit')

            # Call 3: exceeds limit of 2 -> raises SharedQuotaExceeded
            with self.assertRaises(SharedQuotaExceeded) as ctx:
                reserve_grant_use(grant.pk, grant.endpoint)
            self.assertIn('今日请求额度已用完', ctx.exception.read().decode('utf-8'))

    def test_sync_user_grants_creates_model_in_workspace(self):
        from accounts.ai_gateway import sync_user_grants
        from words.models import AIModel
        from words.views import serialize_ai_model
        from words.secret_vault import encrypt

        grant = UserTokenGrant.objects.create(
            account=self.normal_account,
            name='每日激励',
            model_id='deepseek-chat',
            endpoint='https://api.deepseek.com/chat/completions',
            encrypted_key=encrypt('sk-grant-key'),
            daily_limit=50,
            enabled=True,
        )

        with patch('accounts.ai_gateway.learner_id', return_value=self.normal_user.pk):
            sync_user_grants()
            m = AIModel.objects.get(grant_id=grant.pk)
            self.assertEqual(m.display_name, '专属激励 · 每日激励')
            self.assertEqual(m.model_id, 'deepseek-chat')
            self.assertEqual(m.api_key, '')
            self.assertEqual(m.api_key_encrypted, '')

            data = serialize_ai_model(m)
            self.assertTrue(data['is_grant'])
            self.assertFalse(data['is_public'])
            self.assertTrue(data['has_key'])

    def test_warning_text_rendered_in_control_and_user_pages(self):
        self.login_owner()
        # Control home has warning text in the modal
        res_home = self.client.get(reverse('site_control'))
        self.assertEqual(res_home.status_code, 200)
        self.assertContains(res_home, '如发现用技术手段获取apikey将其用于其他将永久封禁用户')

        # Control user details has warning text
        res_details = self.client.get(reverse('control_user_details', args=[self.normal_account.pk]))
        self.assertEqual(res_details.status_code, 200)
        self.assertContains(res_details, '如发现用技术手段获取apikey将其用于其他将永久封禁用户')

        # Settings page has warning text in template JS / UI
        user_client = self.login_user()
        res_settings = user_client.get(reverse('words:settings_page'))
        self.assertEqual(res_settings.status_code, 200)
        self.assertContains(res_settings, '如发现用技术手段获取apikey将其用于其他将永久封禁用户')

    def test_user_cannot_delete_or_edit_grant_model(self):
        from accounts.ai_gateway import sync_user_grants
        from words.models import AIModel
        from words.secret_vault import encrypt

        grant = UserTokenGrant.objects.create(
            account=self.normal_account,
            name='防删测试',
            model_id='deepseek-chat',
            endpoint='https://api.deepseek.com/chat/completions',
            encrypted_key=encrypt('sk-grant-protect'),
            daily_limit=50,
            enabled=True,
        )

        with patch('accounts.ai_gateway.learner_id', return_value=self.normal_user.pk):
            sync_user_grants()
            m = AIModel.objects.get(grant_id=grant.pk)

        user_client = self.login_user()
        del_res = user_client.delete(reverse('words:api_ai_models'), json.dumps({'id': m.id}), content_type='application/json')
        self.assertEqual(del_res.status_code, 403)
        self.assertIn('公共与专属激励模型由站主管理', del_res.json()['error'])

    def test_incentive_model_crud(self):
        from accounts.models import IncentiveModel
        from words.secret_vault import decrypt

        self.login_owner()

        # 1. Create IncentiveModel
        create_res = self.client.post(reverse('control_new', args=['incentive_model']), {
            'name': '专属DeepSeek V3',
            'model_id': 'deepseek-chat',
            'endpoint': 'https://api.deepseek.com/chat/completions',
            'secret': 'sk-test-incentive-key-123',
            'vision': True,
            'enabled': True,
            'default_daily_limit': 100,
        })
        self.assertEqual(create_res.status_code, 302)
        inc = IncentiveModel.objects.get(name='专属DeepSeek V3')
        self.assertEqual(inc.model_id, 'deepseek-chat')
        self.assertEqual(inc.default_daily_limit, 100)
        self.assertTrue(inc.vision)
        self.assertEqual(decrypt(inc.encrypted_key), 'sk-test-incentive-key-123')

        # 2. Edit IncentiveModel
        edit_res = self.client.post(reverse('control_edit', args=['incentive_model', inc.pk]), {
            'name': '专属DeepSeek V3 (更新)',
            'model_id': 'deepseek-reasoner',
            'endpoint': 'https://api.deepseek.com/chat/completions',
            'secret': '',  # leave blank to keep key
            'vision': False,
            'enabled': True,
            'default_daily_limit': 120,
        })
        self.assertEqual(edit_res.status_code, 302)
        inc.refresh_from_db()
        self.assertEqual(inc.name, '专属DeepSeek V3 (更新)')
        self.assertEqual(inc.model_id, 'deepseek-reasoner')
        self.assertEqual(inc.default_daily_limit, 120)
        self.assertEqual(decrypt(inc.encrypted_key), 'sk-test-incentive-key-123')

        # 3. Test IncentiveModel
        fake_response = io.BytesIO(json.dumps({'choices': [{'message': {'content': 'pong'}}]}).encode('utf-8'))
        fake_response.status = 200
        with patch('urllib.request.OpenerDirector.open', return_value=fake_response):
            test_res = self.client.post(reverse('control_incentive_model_test', args=[inc.pk]))
            self.assertEqual(test_res.status_code, 200)
            self.assertTrue(test_res.json()['success'])

        # 4. Delete IncentiveModel
        del_res = self.client.post(reverse('control_action', args=['incentive_model', inc.pk]), {
            'operation': 'delete',
        })
        self.assertEqual(del_res.status_code, 302)
        self.assertFalse(IncentiveModel.objects.filter(pk=inc.pk).exists())

    def test_user_token_with_incentive_model_and_revoke_all(self):
        from accounts.models import IncentiveModel
        from words.secret_vault import encrypt

        self.login_owner()
        inc = IncentiveModel.objects.create(
            name='激励模型A',
            model_id='deepseek-chat',
            endpoint='https://api.deepseek.com/chat/completions',
            encrypted_key=encrypt('sk-inc-key-abc'),
            default_daily_limit=60,
        )

        url = reverse('control_user_token', args=[self.normal_account.pk])

        # GET modal data -> should include incentive_models, shared_models, my_models
        get_res = self.client.get(url)
        self.assertEqual(get_res.status_code, 200)
        data = get_res.json()
        self.assertTrue(any(m['id'] == f'incentive_{inc.pk}' for m in data['incentive_models']))
        self.assertIn('my_models', data)

        # POST save grant with incentive model
        save_res = self.client.post(url, json.dumps({
            'operation': 'save',
            'mode': 'preset',
            'preset_choice': f'incentive_{inc.pk}',
            'daily_limit': 90,
            'enabled': True,
        }), content_type='application/json')
        self.assertEqual(save_res.status_code, 200)
        grant = UserTokenGrant.objects.get(account=self.normal_account)
        self.assertEqual(grant.incentive_model, inc)
        self.assertEqual(grant.daily_limit, 90)

        # Test connection with grant
        fake_response = io.BytesIO(json.dumps({'choices': [{'message': {'content': 'pong'}}]}).encode('utf-8'))
        fake_response.status = 200
        test_url = reverse('control_user_token_test', args=[self.normal_account.pk])
        with patch('urllib.request.OpenerDirector.open', return_value=fake_response):
            t_res = self.client.post(test_url, json.dumps({'grant_id': grant.pk}), content_type='application/json')
            self.assertEqual(t_res.status_code, 200)
            self.assertTrue(t_res.json()['success'])

        # Admin revoke all tokens for this user
        revoke_res = self.client.post(url, json.dumps({
            'operation': 'revoke_all',
        }), content_type='application/json')
        self.assertEqual(revoke_res.status_code, 200)
        self.assertEqual(UserTokenGrant.objects.filter(account=self.normal_account).count(), 0)

    def test_token_grant_application_workflow(self):
        from accounts.models import TokenGrantApplication

        user_client = self.login_user()

        # User submits application
        apply_res = user_client.post(reverse('words:api_token_grant_apply'), json.dumps({
            'reason': '每天考研背单词 100 个',
        }), content_type='application/json')
        self.assertEqual(apply_res.status_code, 200)
        self.assertTrue(apply_res.json()['success'])
        app = TokenGrantApplication.objects.get(account=self.normal_account)
        self.assertEqual(app.status, TokenGrantApplication.Status.PENDING)
        self.assertEqual(app.reason, '每天考研背单词 100 个')

        # User checks status
        status_res = user_client.get(reverse('words:api_token_grant_apply'))
        self.assertEqual(status_res.status_code, 200)
        self.assertEqual(status_res.json()['application']['status'], 'pending')

        # Admin checks control home -> pending badge rendered
        self.login_owner()
        home_res = self.client.get(reverse('site_control'))
        self.assertEqual(home_res.status_code, 200)
        self.assertContains(home_res, '申请专属Token')

        # Admin configures token for applicant -> application auto marked approved
        url = reverse('control_user_token', args=[self.normal_account.pk])
        save_res = self.client.post(url, json.dumps({
            'operation': 'save',
            'mode': 'preset',
            'shared_model_id': self.shared_model.pk,
            'daily_limit': 80,
            'enabled': True,
        }), content_type='application/json')
        self.assertEqual(save_res.status_code, 200)
        app.refresh_from_db()
        self.assertEqual(app.status, TokenGrantApplication.Status.APPROVED)

        # User checks status -> has grant
        status_after = user_client.get(reverse('words:api_token_grant_apply'))
        self.assertTrue(status_after.json()['has_grant'])

        # User cancels / relinquishes token
        cancel_res = user_client.post(reverse('words:api_token_grant_cancel'), json.dumps({}), content_type='application/json')
        self.assertEqual(cancel_res.status_code, 200)
        self.assertFalse(UserTokenGrant.objects.filter(account=self.normal_account).exists())

    def test_banned_user_login_shows_reason(self):
        # 1. 管理员封禁用户并附带自定义原因
        self.login_owner()
        action_url = reverse('control_action', args=['users', self.normal_account.pk])
        ban_res = self.client.post(action_url, {
            'operation': 'ban',
            'ban_reason': '恶意刷取高频 API 接口',
        })
        self.assertRedirects(ban_res, reverse('site_control'))
        self.normal_account.refresh_from_db()
        self.assertFalse(self.normal_account.user.is_active)
        self.assertEqual(self.normal_account.ban_reason, '恶意刷取高频 API 接口')

        # 2. 被封禁用户使用用户名尝试登录 -> 提示封禁并显示原因
        anon_client = Client()
        login_res = anon_client.post(reverse('owner_login'), {
            'username': self.normal_user.username,
            'password': 'initial123',
        })
        self.assertEqual(login_res.status_code, 200)
        self.assertContains(login_res, '该账号已被封禁')
        self.assertContains(login_res, '恶意刷取高频 API 接口')
        wrong_password = anon_client.post(reverse('owner_login'), {
            'username': self.normal_user.username, 'password': 'wrong-password',
        })
        self.assertNotContains(wrong_password, '恶意刷取高频 API 接口')
        self.assertNotContains(wrong_password, '该账号已被封禁')

        # 3. 被封禁用户使用邮箱尝试登录 -> 同样提示封禁并显示原因
        login_email_res = anon_client.post(reverse('owner_login'), {
            'username': self.normal_account.email,
            'password': 'initial123',
        })
        self.assertEqual(login_email_res.status_code, 200)
        self.assertContains(login_email_res, '该账号已被封禁')
        self.assertContains(login_email_res, '恶意刷取高频 API 接口')

        # 4. 管理员解封用户
        unban_res = self.client.post(action_url, {'operation': 'unban'})
        self.assertRedirects(unban_res, reverse('site_control'))
        self.normal_account.refresh_from_db()
        self.assertTrue(self.normal_account.user.is_active)
        self.assertEqual(self.normal_account.ban_reason, '')

        # 5. 解封后可正常登录
        success_login = anon_client.post(reverse('owner_login'), {
            'username': self.normal_user.username,
            'password': 'initial123',
        })
        self.assertEqual(success_login.status_code, 302)

    def test_feedback_admin_reply_and_public_board(self):
        user_client = self.login_user()
        # 1. 用户提交留言
        post_res = user_client.post(reverse('words:api_user_messages_post'), json.dumps({
            'category': 'question',
            'body': '单词学习进度多端如何同步？',
            'contact': 'test@example.com',
            'is_public': True,
        }), content_type='application/json')
        self.assertEqual(post_res.status_code, 200)
        self.assertTrue(post_res.json()['success'])
        msg_id = post_res.json()['id']

        msg = SupportMessage.objects.get(pk=msg_id)
        self.assertEqual(msg.body, '单词学习进度多端如何同步？')
        self.assertTrue(msg.is_public)
        self.assertEqual(msg.admin_reply, '')

        # 2. 管理员查看反馈列表并进行官方回复
        self.login_owner()
        inbox_res = self.client.get(reverse('control_feedback'))
        self.assertEqual(inbox_res.status_code, 200)
        self.assertContains(inbox_res, '单词学习进度多端如何同步？')

        reply_res = self.client.post(reverse('control_feedback_status', args=[msg_id]), {
            'operation': 'reply',
            'admin_reply': '只需登录相同账号，系统将在云端自动双向同步学习进度。',
            'is_public': 'on',
            'has_public_field': '1',
            'from_status': 'pending',
        })
        self.assertRedirects(reply_res, reverse('control_feedback'))

        msg.refresh_from_db()
        self.assertEqual(msg.admin_reply, '只需登录相同账号，系统将在云端自动双向同步学习进度。')
        self.assertIsNotNone(msg.replied_at)
        self.assertIsNotNone(msg.resolved_at)
        self.assertFalse(msg.is_read)
        self.assertTrue(msg.is_public)

        # 3. 用户在 api_user_messages 中读取到该官方回复与未读状态
        messages_res = user_client.get(reverse('words:api_user_messages'))
        self.assertEqual(messages_res.status_code, 200)
        data = messages_res.json()
        self.assertGreaterEqual(data['unread_count'], 1)
        self.assertEqual(len(data['my_messages']), 1)
        self.assertEqual(data['my_messages'][0]['admin_reply'], '只需登录相同账号，系统将在云端自动双向同步学习进度。')
        self.assertFalse(data['my_messages'][0]['is_read'])

        # 公开留言板中包含了该公开答疑（且用户名已脱敏）
        self.assertEqual(len(data['public_messages']), 1)
        self.assertEqual(data['public_messages'][0]['body'], '单词学习进度多端如何同步？')
        self.assertEqual(data['public_messages'][0]['admin_reply'], '只需登录相同账号，系统将在云端自动双向同步学习进度。')
        self.assertIn('*', data['public_messages'][0]['author'])

        # 4. 用户标为已读
        read_res = user_client.post(reverse('words:api_user_messages_read'), json.dumps({
            'type': 'feedback', 'id': msg_id,
        }), content_type='application/json')
        self.assertEqual(read_res.status_code, 200)
        msg.refresh_from_db()
        self.assertTrue(msg.is_read)

        # 5. 管理员切换公开状态为私密
        toggle_res = self.client.post(reverse('control_feedback_status', args=[msg_id]), {
            'operation': 'toggle_public',
        })
        msg.refresh_from_db()
        self.assertFalse(msg.is_public)

        # 用户再次查看公开留言板，私密留言不再公开展示
        messages_res2 = user_client.get(reverse('words:api_user_messages'))
        self.assertEqual(len(messages_res2.json()['public_messages']), 0)

    def test_token_grant_application_admin_reply_and_messages(self):
        user_client = self.login_user()

        # 1. 用户提交专属 Token 申请
        app_res = user_client.post(reverse('words:api_token_grant_apply'), json.dumps({
            'reason': '准备考研英语，申请 DeepSeek 专属模型进行长难句和词汇精读。',
        }), content_type='application/json')
        self.assertEqual(app_res.status_code, 200)
        app = TokenGrantApplication.objects.get(account=self.normal_account, status=TokenGrantApplication.Status.PENDING)
        self.assertEqual(app.reason, '准备考研英语，申请 DeepSeek 专属模型进行长难句和词汇精读。')

        # 2. 管理员审核通过并附带个性化审核寄语/回复
        self.login_owner()
        save_res = self.client.post(reverse('control_user_token', args=[self.normal_account.pk]), json.dumps({
            'operation': 'save',
            'mode': 'preset',
            'shared_model_id': self.shared_model.pk,
            'daily_limit': 100,
            'enabled': True,
            'admin_reply': '已为你配置每日 100 次的专属模型配额，考研加油！',
        }), content_type='application/json')
        self.assertEqual(save_res.status_code, 200)

        app.refresh_from_db()
        self.assertEqual(app.status, TokenGrantApplication.Status.APPROVED)
        self.assertEqual(app.admin_reply, '已为你配置每日 100 次的专属模型配额，考研加油！')
        self.assertFalse(app.is_read)

        # 3. 用户在消息中心看到专属 Token 的审核通过及寄语回复
        msg_res = user_client.get(reverse('words:api_user_messages'))
        self.assertEqual(msg_res.status_code, 200)
        data = msg_res.json()
        token_msg = [m for m in data['my_messages'] if m['type'] == 'token_grant'][0]
        self.assertEqual(token_msg['status'], 'approved')
        self.assertEqual(token_msg['admin_reply'], '已为你配置每日 100 次的专属模型配额，考研加油！')
        self.assertFalse(token_msg['is_read'])

        # 4. 全部标为已读
        read_all = user_client.post(reverse('words:api_user_messages_read'), json.dumps({
            'type': 'all',
        }), content_type='application/json')
        self.assertEqual(read_all.status_code, 200)
        app.refresh_from_db()
        self.assertTrue(app.is_read)
