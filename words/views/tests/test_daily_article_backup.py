"""Daily article backup roundtrip; lives in views/tests for local-web mode discovery."""

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from words.models import DailyArticle, Note, StudyProgress, Unit, Word


class DailyArticleBackupTests(TestCase):
    def setUp(self):
        self.unit = Unit.objects.create(number=1, name='List 1', category='required', word_count=1)
        self.word = Word.objects.create(word='articleword', unit=self.unit, category='required')
        self.article = DailyArticle.objects.create(
            date=timezone.localdate(), title='Title', passage='Passage', translation='译文')
        self.article.words.add(self.word)
        self.created_at = self.article.created_at

    def test_restore_keeps_articles_without_article_key(self):
        response = self.client.post(reverse('words:api_restore'), {'settings': {}},
                                    content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(DailyArticle.objects.filter(pk=self.article.pk).exists())

    def test_restore_rebuilds_article_word_links_by_text(self):
        progress = StudyProgress.objects.create(word=self.word, status='mastered')
        note = Note.objects.create(word=self.word, content='note')
        backup = {
            'version': '2.1',
            'settings': {},
            'units': [{'number': 1, 'name': 'List 1', 'category': 'required', 'word_count': 0}],
            'words': [{'word': 'articleword', 'unit_number': 1, 'list_number': 1,
                       'category': 'required'}],
            'progress': [],
            'study_records': [],
            'notes': [],
            'daily_articles': [{
                'date': self.article.date.isoformat(), 'title': 'Restored',
                'passage': 'Body', 'translation': '',
                'created_at': self.created_at.isoformat(), 'words': ['articleword'],
            }],
        }
        self.unit.delete()
        DailyArticle.objects.all().delete()
        self.assertFalse(Word.objects.filter(pk=self.word.pk).exists())
        self.assertEqual((StudyProgress.objects.count(), Note.objects.count()), (0, 0))

        response = self.client.post(reverse('words:api_restore'), backup, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        restored_word = Word.objects.get()
        restored = DailyArticle.objects.get()
        self.assertEqual(restored.title, 'Restored')
        self.assertEqual(restored.created_at, self.created_at)
        self.assertEqual(list(restored.words.all()), [restored_word])
        self.assertNotEqual(restored_word.pk, self.word.pk)
