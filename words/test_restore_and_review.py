from datetime import date

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .models import (AIModel, ExamQuestion, StudyPlan, StudyPreset, StudyProgress,
                     StudyRecord, Unit, Word, WritingPhrase, WritingPractice)


class RestoreAndReviewTests(TestCase):
    def setUp(self):
        if getattr(settings, 'SERVER_MODE', False):
            from accounts.models import Account
            user = get_user_model().objects.create_superuser(settings.OWNER_USERNAME, password='sample-password')
            self.account = Account.objects.create(user=user)
            login = self.client.post(reverse('owner_login'), {'username': user.username, 'password': 'sample-password'})
            self.assertEqual(login.status_code, 302)

    def backup(self):
        return self.client.get(reverse('words:api_backup')).json()

    def restore(self, payload):
        response = self.client.post(reverse('words:api_restore'), payload, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)

    def test_writing_backup_restores_original_question_after_id_collision(self):
        original = ExamQuestion.objects.create(year=2098, exam_type='english1', question_type='big_essay', title='A')
        practice = WritingPractice.objects.create(question=original, user_input='Answer')
        WritingPhrase.objects.create(practice=practice, phrase='example', phrase_type='error', is_collected=False)
        payload = self.backup()
        old_id = original.pk
        original.delete()
        ExamQuestion.objects.create(pk=old_id, year=2097, exam_type='english2', question_type='big_essay', title='B')
        self.restore(payload)
        restored = WritingPractice.objects.get()
        self.assertEqual(restored.question.title, 'A')
        self.assertNotEqual(restored.question_id, old_id)
        self.assertEqual(restored.created_at, practice.created_at)
        self.assertEqual(restored.phrases.values_list('phrase_type', 'is_collected').get(), ('error', False))

    def test_empty_backup_categories_clear_only_the_included_records(self):
        unit = Unit.objects.create(number=99, name='Sample')
        word = Word.objects.create(word='keep', unit=unit)
        StudyRecord.objects.create(word=word, action='known')
        StudyPreset.objects.create(name='later', preset_type='review')
        self.restore({'study_records': []})
        self.assertFalse(StudyRecord.objects.exists())
        self.assertTrue(StudyPreset.objects.exists())
        self.restore({'presets': []})
        self.assertFalse(StudyPreset.objects.exists())

    def test_legacy_writing_backup_requires_evidence_for_the_question_id(self):
        q = ExamQuestion.objects.create(year=2098, exam_type='english1', question_type='big_essay')
        WritingPractice.objects.create(question=q, user_input='original')
        payload = self.backup()
        del payload['writing_questions']
        del payload['writing_practices'][0]['question_key']
        self.restore(payload)
        self.restore(payload)
        WritingPractice.objects.all().update(user_input='different')
        with self.assertLogs('words.views', level='ERROR'):
            response = self.client.post(reverse('words:api_restore'), payload, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(WritingPractice.objects.get().user_input, 'different')

    def test_model_secrets_stay_with_matching_configuration(self):
        model = AIModel.objects.create(model_id='example', api_key_encrypted='local-ciphertext')
        grant_id = 1
        if getattr(settings, 'SERVER_MODE', False):
            from accounts.models import UserTokenGrant
            grant_id = UserTokenGrant.objects.create(account=self.account, name='Test grant', model_id='managed',
                                                     endpoint='https://example.test/v1').pk
        grant = AIModel.objects.create(model_id='managed', grant_id=grant_id)
        payload = self.backup()
        self.assertNotIn('local-ciphertext', str(payload))
        self.assertEqual([m['id'] for m in payload['ai_models']], [model.pk])
        self.restore(payload)
        self.assertEqual(AIModel.objects.get(model_id='example').api_key_encrypted, 'local-ciphertext')
        self.assertTrue(AIModel.objects.filter(pk=grant.pk, grant_id=grant_id).exists())
        payload['ai_models'][0]['endpoint'] = 'https://different.example.test/v1'
        self.restore(payload)
        self.assertFalse(AIModel.objects.get(model_id='example').api_key_encrypted)

    def test_plan_restore_and_failed_replacement(self):
        plan = StudyPlan.objects.create(name='original', is_active=True)
        StudyPlan.objects.filter(pk=plan.pk).update(start_date=date(2024, 1, 2))
        self.restore(self.backup())
        response = self.client.post(reverse('words:api_plan_create'), {'target_date': '2026-02-30'},
                                    content_type='application/json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(StudyPlan.objects.get(is_active=True).start_date, date(2024, 1, 2))

    def test_random_review_refresh_keeps_each_batch(self):
        unit = Unit.objects.create(number=99, name='Sample')
        for i in range(4):
            word = Word.objects.create(word=f'word-{i}', unit=unit)
            StudyProgress.objects.create(word=word, status='learning')
        url = reverse('words:review_session')
        def page(query):
            return self.client.get(url + query).context
        first = page('?mode=random&count=2&scope=unmastered')
        a = first['words_data']
        StudyProgress.objects.filter(word_id=a[0]['id']).update(status='mastered')
        refreshed = page(first['random_page_url'])
        self.assertEqual([w['id'] for w in refreshed['words_data']], [w['id'] for w in a])
        second = page(first['next_random_url'])
        b = second['words_data']
        self.assertEqual(len(a), 2)
        self.assertEqual(len(b), 2)
        self.assertEqual(len({w['id'] for w in a + b}), 4)
        self.assertEqual(page(second['random_page_url'])['words_data'], b)
        self.assertEqual(second['remaining_due'], 0)
