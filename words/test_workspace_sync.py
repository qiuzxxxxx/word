"""Regression coverage for full workspace synchronization and vocabulary edits."""
from copy import deepcopy

from django.test import RequestFactory, TestCase
from django.utils import timezone

from words.cloud_sync import apply_workspace_snapshot, export_workspace_snapshot
from words.desktop_cloud import _learning_snapshot
from words.models import DailyArticle, Note, StudyProgress, Unit, Word
from words.views import api_word_update


class WorkspaceSnapshotTests(TestCase):
    def setUp(self):
        self.unit = Unit.objects.create(number=1, name='Source', category='required', word_count=1)
        self.word = Word.objects.create(word='example', unit=self.unit, category='required')

    def snapshot(self):
        return _learning_snapshot(export_workspace_snapshot())

    def test_deleted_words_and_units_do_not_return_on_roundtrip(self):
        StudyProgress.objects.create(word=self.word, status='mastered')
        Note.objects.create(word=self.word, content='old note')
        before = self.snapshot()
        self.unit.delete()
        after = self.snapshot()
        apply_workspace_snapshot(before)
        self.assertTrue(Word.objects.filter(word='example').exists())
        apply_workspace_snapshot(after)
        self.assertFalse(Word.objects.exists())
        self.assertFalse(Unit.objects.exists())
        self.assertFalse(StudyProgress.objects.exists())
        self.assertFalse(Note.objects.exists())
        apply_workspace_snapshot(self.snapshot())
        self.assertFalse(Word.objects.exists())

    def test_renamed_word_replaces_old_spelling(self):
        original = self.snapshot()
        self.word.word = 'renamed'
        self.word.save()
        renamed = self.snapshot()
        apply_workspace_snapshot(original)
        apply_workspace_snapshot(renamed)
        self.assertEqual(list(Word.objects.values_list('word', flat=True)), ['renamed'])

    def test_daily_article_roundtrip_remaps_word_ids_and_preserves_time(self):
        article = DailyArticle.objects.create(date=timezone.localdate(), title='Title',
                                              passage='Passage', translation='Translation')
        article.words.add(self.word)
        created_at = article.created_at
        snapshot = self.snapshot()
        self.unit.delete()
        DailyArticle.objects.all().delete()
        apply_workspace_snapshot(snapshot)
        restored = DailyArticle.objects.get()
        self.assertEqual((restored.title, restored.passage, restored.translation),
                         ('Title', 'Passage', 'Translation'))
        self.assertEqual(restored.created_at, created_at)
        self.assertEqual(list(restored.words.values_list('word', flat=True)), ['example'])
        self.assertNotEqual(restored.words.get().pk, self.word.pk)
        snapshot['daily_articles'] = []
        apply_workspace_snapshot(snapshot)
        self.assertFalse(DailyArticle.objects.exists())

    def test_old_snapshot_without_articles_keeps_existing_articles(self):
        article = DailyArticle.objects.create(date=timezone.localdate(), title='Keep', passage='Text')
        snapshot = self.snapshot()
        del snapshot['daily_articles']
        apply_workspace_snapshot(snapshot)
        self.assertTrue(DailyArticle.objects.filter(pk=article.pk).exists())

    def test_invalid_vocabulary_cannot_delete_existing_data(self):
        for field, value in [('words', [{}]), ('units', [{}])]:
            with self.subTest(field=field):
                snapshot = self.snapshot()
                snapshot[field] = value
                with self.assertRaises(ValueError):
                    apply_workspace_snapshot(snapshot)
                self.assertTrue(Word.objects.filter(pk=self.word.pk).exists())

    def test_invalid_article_rolls_back_vocabulary_deletions(self):
        snapshot = self.snapshot()
        snapshot['words'] = []
        snapshot['daily_articles'] = [{}]
        with self.assertRaises(KeyError):
            apply_workspace_snapshot(snapshot)
        self.assertTrue(Word.objects.filter(pk=self.word.pk).exists())

    def test_moving_word_updates_both_unit_counts(self):
        target = Unit.objects.create(number=2, name='Target', category='required')
        request = RequestFactory().post('/api/word/update/', {'unit_number': target.number},
                                        content_type='application/json')
        response = api_word_update(request, self.word.pk)
        self.assertEqual(response.status_code, 200)
        self.unit.refresh_from_db()
        target.refresh_from_db()
        self.assertEqual(self.unit.word_count, 0)
        self.assertEqual(target.word_count, 1)

    def test_snapshot_recounts_units_after_move(self):
        snapshot = deepcopy(self.snapshot())
        snapshot['units'].append({'number': 2, 'name': 'Target', 'category': 'required', 'word_count': 0})
        snapshot['words'][0]['unit_number'] = 2
        apply_workspace_snapshot(snapshot)
        self.assertEqual(Unit.objects.get(number=1).word_count, 0)
        self.assertEqual(Unit.objects.get(number=2).word_count, 1)
