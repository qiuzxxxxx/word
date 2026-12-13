"""Daily article backup: export carries the article, restore maps words by text."""
import json

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from words.models import DailyArticle, StudyProgress, Unit, UserSettings, Word
from words.views import _build_backup_payload


class DailyArticleBackupTests(TestCase):
    def setUp(self):
        self.unit = Unit.objects.create(number=1, name='List 1', category='required', word_count=1)
        self.word = Word.objects.create(word='articleword', unit=self.unit, category='required')
        self.article = DailyArticle.objects.create(
            date=timezone.localdate(), title='Title', passage='Passage', translation='译文')
        self.article.words.add(self.word)
        self.created_at = self.article.created_at

    def test_backup_contains_article_with_stable_word_text(self):
        payload = _build_backup_payload(UserSettings.get_settings())
        self.assertEqual(payload['daily_articles'][0]['words'], ['articleword'])
        self.assertEqual(payload['daily_articles'][0]['created_at'], self.created_at.isoformat())

    def test_restore_rebuilds_article_and_link_after_word_ids_change(self):
        payload = _build_backup_payload(UserSettings.get_settings())
        StudyProgress.objects.create(word=self.word, status='mastered')
        old_word_id = self.word.pk
        self.unit.delete()
        DailyArticle.objects.all().delete()
        self.assertFalse(Word.objects.filter(pk=old_word_id).exists())

        response = self.client.post(reverse('words:api_restore'), json.dumps(payload),
                                    content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        restored_word = Word.objects.get(word='articleword')
        restored = DailyArticle.objects.get()
        self.assertNotEqual(restored_word.pk, old_word_id)
        self.assertEqual((restored.title, restored.passage, restored.translation),
                         ('Title', 'Passage', '译文'))
        self.assertEqual(restored.created_at, self.created_at)
        self.assertEqual(list(restored.words.all()), [restored_word])

    def test_old_backup_without_articles_keeps_existing_articles(self):
        response = self.client.post(reverse('words:api_restore'), {'settings': {}},
                                    content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(DailyArticle.objects.filter(pk=self.article.pk).exists())
