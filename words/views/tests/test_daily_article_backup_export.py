import json

from django.test import SimpleTestCase, override_settings

if not getattr(__import__('django.conf').conf.settings, 'SERVER_MODE', False):
    raise __import__('unittest').SkipTest('Local web settings required.')

from django.urls import reverse
from django.utils import timezone

from words.models import DailyArticle, StudyProgress, UserSettings, Unit, Word
from words.views import _build_backup_payload


class DailyArticleBackupExportTests(SimpleTestCase):
    def test_export_carries_articles(self):
        payload = _build_backup_payload(UserSettings.get_settings())
        self.assertIn('daily_articles', payload)
