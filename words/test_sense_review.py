import json
from contextlib import nullcontext
from unittest import SkipTest
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

if not getattr(settings, 'SERVER_MODE', False):
    raise SkipTest('Sense practice is available in web mode.')

from accounts.models import Account
from .cloud_sync import apply_workspace_snapshot, export_workspace_snapshot
from .models import StudyProgress, Unit, Word, WordSenseAttempt
from .sense_review import describe_senses


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=['testserver'])
class SenseReviewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(settings.OWNER_USERNAME, password='testowner')
        Account.objects.create(user=self.user)
        response = self.client.post(reverse('owner_login'), {'username': self.user.username, 'password': 'testowner'})
        self.assertEqual(response.status_code, 302)
        self.entry = reverse('words:sense_review')
        self.unit = Unit.objects.create(number=1, name='Sample')
        self.address = self.word('address', {'n.': ['演说；地址，住址'], 'v.': ['解决；处理，应对']},
                                 example_en='We need to address the problem.', example_zh='我们需要处理这个问题。')
        self.issue = self.word('issue', {'n.': ['问题；期号']})

    def word(self, name, senses, **fields):
        word = Word.objects.create(unit=self.unit, word=name, meanings_by_pos=json.dumps(senses), **fields)
        StudyProgress.objects.create(word=word, status='mastered')
        return word

    def record(self, word, index, correct):
        sense = describe_senses(word)[index]
        WordSenseAttempt.objects.create(word=word, sense_key=sense['key'], round_id=uuid4(), position=0, correct=correct)

    def test_prioritizes_a_recent_error_and_tracks_meanings_independently(self):
        self.record(self.address, 1, True)
        self.record(self.address, 1, True)
        self.record(self.address, 3, False)
        excluded = self.word('forget', {'v.': ['忘记']})
        StudyProgress.objects.filter(word=excluded).update(is_excluded=True)
        self.record(excluded, 0, False)

        self.assertContains(self.client.get(reverse('words:review_start')), '词义专项')
        detail = self.client.get(reverse('words:word_detail', args=[self.address.pk]))
        self.assertEqual([(sense['meaning'], sense['label']) for sense in detail.context['senses']], [
            ('演说', '未测'), ('地址，住址', '已掌握'), ('解决', '未测'), ('处理，应对', '需巩固'),
        ])
        run = self.client.get(self.entry)['Location']
        first = self.client.get(run)
        self.assertContains(first, 'We need to ____ the problem.')
        self.assertNotContains(first, 'We need to address the problem.')
        self.assertEqual(first.context['question']['meaning'], '处理，应对')
        self.assertEqual(first.context['round_size'], 2)

        blank = self.client.post(run, {'position': 0, 'answer': '　'})
        self.assertContains(blank, '请输入英文单词')
        self.assertEqual(WordSenseAttempt.objects.count(), 4)
        self.assertEqual(self.client.post(run, {'position': 0, 'answer': 'Address'})['Location'], run)
        self.assertEqual(self.client.get(run).context['question']['meaning'], '问题')
        self.client.post(run, {'position': 0, 'answer': 'wrong'})
        self.assertEqual(WordSenseAttempt.objects.count(), 5)

        wrong = self.client.post(run, {'position': 1, 'answer': 'wrong'}, follow=True)
        self.assertEqual(wrong.context['wrong'], self.issue)
        self.assertContains(wrong, '正确答案是')
        completed = self.client.get(run)
        self.assertContains(completed, '答对 1 / 2 个义项')
        self.assertEqual(describe_senses(self.issue)[0]['label'], '需巩固')
        self.assertEqual(describe_senses(self.address)[3]['label'], '巩固中')
        self.assertEqual(describe_senses(self.address)[1]['label'], '已掌握')

    def test_targeted_round_cannot_be_shared_across_accounts(self):
        run = self.client.get(self.entry, {'word': self.address.pk})['Location']
        self.assertEqual(self.client.get(run).context['round_size'], 1)
        self.assertEqual(self.client.get(run + 'corrupt').status_code, 400)
        other = get_user_model().objects.create_user('other-reader', password='test1234')
        Account.objects.create(user=other)
        client = Client()
        with patch('accounts.auth.user_workspace', return_value=nullcontext()):
            self.assertEqual(client.post(reverse('owner_login'), {'username': other.username, 'password': 'test1234'}).status_code, 302)
            self.assertEqual(client.get(run).status_code, 404)

    def test_meaning_choices_exclude_known_synonyms_and_new_words_stay_out_of_queue(self):
        for name, meaning in (('speech', '演说'), ('survey', '调查'), ('garden', '花园'), ('sugar', '糖')):
            Word.objects.create(unit=self.unit, word=name, meanings=json.dumps([meaning]))
        run = self.client.get(self.entry)['Location']
        question = self.client.get(run)
        self.assertEqual(question.context['round_size'], 2)
        self.assertEqual(question.context['question']['meaning'], '演说')
        self.assertIn('address', question.context['choices'])
        self.assertNotIn('speech', question.context['choices'])
        self.assertEqual(len(question.context['choices']), 4)
        self.assertContains(question, '选出对应的英文单词')

    def test_web_backup_reset_and_older_desktop_sync_keep_the_expected_records(self):
        self.record(self.address, 1, True)
        before = WordSenseAttempt.objects.get().answered_at
        self.assertLessEqual(before, timezone.now())
        backup = self.client.get(reverse('words:api_backup')).json()
        exported = backup['sense_attempts']
        self.assertEqual(len(exported), 1)
        apply_workspace_snapshot(export_workspace_snapshot(), target_user_id=self.user.pk, desktop_upload=True)
        self.assertEqual(WordSenseAttempt.objects.count(), 1)
        self.assertEqual(self.client.post(reverse('words:api_reset_progress'), {'scope': 'unit', 'unit_number': 1},
                                          content_type='application/json').status_code, 200)
        self.assertFalse(WordSenseAttempt.objects.exists())
        self.assertTrue(self.client.post(reverse('words:api_restore'), backup, content_type='application/json').json()['success'])
        self.assertEqual(WordSenseAttempt.objects.get().answered_at, before)
        self.assertTrue(self.client.post(reverse('words:api_restore'), {k: v for k, v in backup.items() if k != 'sense_attempts'},
                                         content_type='application/json').json()['success'])
        self.assertEqual(WordSenseAttempt.objects.count(), 1)
