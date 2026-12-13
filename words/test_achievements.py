from datetime import datetime, timedelta, timezone as datetime_timezone
from unittest import SkipTest

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

if not getattr(settings, 'SERVER_MODE', False):
    raise SkipTest('Achievement notifications are exercised through the web app.')

from accounts.models import Account, WorkspaceSyncState
from .cloud_sync import apply_workspace_snapshot, export_workspace_snapshot
from .models import Achievement, DailyCheckIn, StudyProgress, StudyRecord, Unit, UserAchievement, Word


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=['testserver'])
class AchievementTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(settings.OWNER_USERNAME, password='testowner')
        self.account = Account.objects.create(user=self.user)
        login = self.client.post(reverse('owner_login'), {'username': self.user.username, 'password': 'testowner'})
        self.assertEqual(login.status_code, 302)
        self.url = reverse('words:api_achievements')
        self.unit = Unit.objects.create(number=1, name='Review')
        self.word = Word.objects.create(unit=self.unit, word='reward', meanings='["奖励"]')

    def post(self, url, data):
        return self.client.post(url, data, content_type='application/json')

    def pending(self):
        return self.client.get(self.url, {'scope': 'pending'}).json()['pending']

    def test_earning_badges_from_the_learning_response_then_wearing_and_acknowledging(self):
        today = timezone.localdate()
        words = Word.objects.bulk_create([Word(unit=self.unit, word=f'review-{i}') for i in range(99)])
        StudyProgress.objects.bulk_create([
            StudyProgress(word=word, status='mastered', learned_date=today if i < 29 else today - timedelta(days=5))
            for i, word in enumerate(words)
        ])
        StudyRecord.objects.bulk_create([StudyRecord(word=self.word, action='known') for _ in range(19)])
        StudyRecord.objects.create(word=self.word, action='skip')
        for days in (1, 2):
            DailyCheckIn.objects.create(date=today - timedelta(days=days), is_checked=True)

        response = self.post(reverse('words:api_spelling_check', args=[self.word.pk]), {'answer': 'reward'})
        self.assertEqual(response['X-Vocab-Achievements'], '1')
        badges = {badge['key']: badge for badge in self.pending()}
        self.assertEqual(set(badges), {'streak_3', 'words_100', 'accuracy_80', 'accuracy_90', 'accuracy_100'})
        self.assertEqual(badges['words_100']['art'], 4)
        self.assertTrue(badges['words_100']['quote'])
        self.assertEqual(self.post(self.url, {'action': 'update', 'wear': 'words_2000'}).status_code, 400)
        before = WorkspaceSyncState.objects.get(account=self.account).revision
        update = self.post(self.url, {'action': 'update', 'wear': 'words_100', 'seen': list(badges)}).json()
        self.assertEqual(update['worn']['key'], 'words_100')
        self.assertEqual(update['total_count'], 14)
        self.assertEqual(self.pending(), [])
        self.assertEqual(WorkspaceSyncState.objects.get(account=self.account).revision, before)
        self.assertEqual(self.client.get(self.url).json()['worn']['name'], '初窥门径')
        self.account.refresh_from_db()
        self.assertEqual(self.account.worn_achievement_revision, 1)

        response = self.post(reverse('words:api_spelling_check', args=[self.word.pk]), {'answer': 'reward'})
        self.assertNotIn('X-Vocab-Achievements', response)
        self.assertEqual(UserAchievement.objects.filter(user=self.user).count(), 5)
        self.assertIsNone(self.post(self.url, {'action': 'update', 'wear': ''}).json()['worn'])
        self.account.refresh_from_db()
        self.assertEqual(self.account.worn_achievement_revision, 2)

    def test_profile_shows_the_original_acquisition_time_in_site_timezone(self):
        badge = Achievement.objects.get(key='streak_3')
        award = UserAchievement.objects.create(user=self.user, achievement=badge)
        earned = datetime(2026, 11, 29, 23, 24, tzinfo=datetime_timezone.utc)
        UserAchievement.objects.filter(pk=award.pk).update(unlocked_at=earned)

        self.assertNotContains(self.client.get(reverse('account_profile')), '三日坚持')
        worn = self.post(self.url, {'action': 'update', 'wear': 'streak_3'}).json()['worn']
        self.assertEqual(worn['unlocked_at'], earned.isoformat())
        self.assertEqual(worn['unlocked_label'], '2026-11-30 07:24')
        profile = self.client.get(reverse('account_profile'))
        self.assertContains(profile, '三日坚持')
        self.assertContains(profile, '获得于 2026-11-30 07:24')
        self.assertContains(profile, 'data-art="0"')

        self.post(self.url, {'action': 'update', 'wear': ''})
        self.assertNotContains(self.client.get(reverse('account_profile')), '三日坚持')

    def test_learning_time_unlock_and_stale_desktop_upload_preserves_awarded_badges(self):
        today = timezone.localdate()
        DailyCheckIn.objects.create(date=today, study_duration=3590)
        stale_snapshot = export_workspace_snapshot()
        duration_api = reverse('words:api_study_duration')
        response = self.post(duration_api, {'seconds': 10})
        self.assertEqual(response['X-Vocab-Achievements'], '1')
        self.assertEqual([badge['key'] for badge in self.pending()], ['time_60'])
        self.post(self.url, {'action': 'update', 'wear': 'time_60', 'seen': ['time_60']})
        apply_workspace_snapshot(stale_snapshot, target_user_id=self.user.pk, desktop_upload=True)
        self.assertEqual(self.client.get(self.url).json()['worn']['key'], 'time_60')
        self.assertEqual(self.pending(), [])

    def test_historical_streak_is_reconciled_without_rounding_accuracy_to_perfect(self):
        today = timezone.localdate()
        for days in (4, 5, 6):
            DailyCheckIn.objects.create(date=today - timedelta(days=days), is_checked=True)
        StudyRecord.objects.bulk_create([StudyRecord(word=self.word, action='known') for _ in range(200)])
        StudyRecord.objects.create(word=self.word, action='unknown')
        result = self.post(self.url, {'action': 'check'}).json()
        self.assertEqual({badge['key'] for badge in result['pending']}, {'streak_3', 'accuracy_80', 'accuracy_90'})
        self.assertFalse(UserAchievement.objects.filter(user=self.user, achievement__key='accuracy_100').exists())
        self.assertEqual(Achievement.objects.get(key='accuracy_100').description, '最近 24 小时至少作答 20 次，全部答对')
