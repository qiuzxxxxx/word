"""Backup coverage for the daily article, which uses stable word text rather than IDs."""
import json

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from words.models import DailyArticle, Unit, UserSettings, Word
from words.views import _build_backup_payload


class DailyArticleBackupTests(TestCase):
    def setUp(self):
        self.unit = Unit.objects.create(number=1, name='List 1', category='required', word_count=1)
        self.word = Word.objects.create(word='articleword', unit=self.unit, category='required')

    def test_backup_roundtrip_restores_article_and_word_link(self):
        article = DailyArticle.objects.create(
            date=timezone.localdate(), title='Title', passage='Passage', translation='译文')
        article.words.add(self.word)
        created_at = article.created_at
        payload = _build_backup_payload(UserSettings.get_settings())
        self.assertEqual(payload['daily_articles'][0]['words'], ['articleword'])
        self.unit.delete()
        DailyArticle.objects.all().delete()

        response = self.client.post(reverse('words:api_restore'), json.dumps(payload),
                                    content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        restored = DailyArticle.objects.get()
        self.assertEqual((restored.title, restored.passage, restored.translation),
                         ('Title', 'Passage', '译文'))
        self.assertEqual(restored.created_at, created_at)
        self.assertEqual(list(restored.words.values_list('word', flat=True)), ['articleword'])

    def test_old_backup_keeps_existing_articles(self):
        article = DailyArticle.objects.create(date=timezone.localdate(), title='Keep', passage='Text')
        response = self.client.post(reverse('words:api_restore'), {'settings': {}},
                                    content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(DailyArticle.objects.filter(pk=article.pk).exists())
