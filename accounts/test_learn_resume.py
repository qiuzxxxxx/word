from contextlib import nullcontext
from unittest import SkipTest
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

if not getattr(settings, 'SERVER_MODE', False):
    raise SkipTest('Account checkpoint tests require the web settings.')

from accounts.models import Account
from words.models import StudyProgress, Unit, Word


@override_settings(SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=['testserver'])
class LearnResumeTests(TestCase):
    def setUp(self):
        self.url = reverse('words:api_learn_resume')
        self.learn_start = reverse('words:learn_start')
        self.learn_session = reverse('words:learn_session')
        owner = get_user_model().objects.create_superuser(settings.OWNER_USERNAME, password='learn-test')
        Account.objects.create(user=owner)
        self.login(self.client, owner.username)
        unit = Unit.objects.create(number=1, name='Test unit', category='basic')
        self.first = Word.objects.create(unit=unit, word='example')
        self.second = Word.objects.create(unit=unit, word='mention')
        StudyProgress.objects.create(word=self.first, status='mastered')
        self.snapshot = {
            'queue': [[self.second.pk, 0], [self.first.pk, 0], [self.second.pk, 1]],
            'index': 2, 'mode': 'random', 'checkMode': 'gates',
            'gateRepeats': 2, 'gateInterleave': 1,
            'counts': {'mastered': 1, 'unknown': 1}, 'gateDoneIds': [self.first.pk],
            'gateWrongIds': [self.first.pk], 'gateCountedAs': {str(self.second.pk): 'mastered'},
            'position': {'stage': 2, 'round': 1, 'wrong': 0, 'clean': True, 'checked': False},
        }

    def login(self, client, username):
        response = client.post(reverse('owner_login'), {'username': username, 'password': 'learn-test'})
        self.assertEqual(response.status_code, 302)

    def save(self, client, previous, snapshot, revision=None):
        return client.post(self.url, {'previous': previous, 'revision': revision or str(uuid4()), 'snapshot': snapshot},
                           content_type='application/json')

    def test_second_device_restores_queue_and_exact_stage(self):
        revision = str(uuid4())
        self.assertEqual(self.save(self.client, None, self.snapshot, revision).status_code, 200)
        second_device = Client()
        self.login(second_device, settings.OWNER_USERNAME)
        start = second_device.get(self.learn_start).context['learn_sync']
        self.assertEqual(start['snapshot']['total'], 2)
        response = second_device.get(self.learn_session, {'resume': 1})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([[w['id'], w['interleave_no']] for w in response.context['words_data']], self.snapshot['queue'])
        restored = response.context['learn_sync']['snapshot']
        self.assertEqual(restored['index'], 2)
        self.assertEqual(restored['position'], self.snapshot['position'])
        self.assertEqual(restored['gateCountedAs'], self.snapshot['gateCountedAs'])
        self.assertEqual(self.save(self.client, revision, None).status_code, 401)

    def test_retry_is_idempotent_and_stale_writes_cannot_restore_discarded_progress(self):
        revision = str(uuid4())
        self.assertEqual(self.save(self.client, None, self.snapshot, revision).status_code, 200)
        self.assertEqual(self.save(self.client, None, self.snapshot, revision).status_code, 200)
        self.assertEqual(self.save(self.client, revision, None).status_code, 200)
        self.assertEqual(self.save(self.client, revision, self.snapshot).status_code, 409)
        self.assertIsNone(self.client.get(self.learn_start).context['learn_sync']['snapshot'])

    def test_account_isolation_and_invalid_queue(self):
        self.assertEqual(self.save(self.client, None, {**self.snapshot, 'index': 3}).status_code, 400)
        self.assertEqual(self.save(self.client, None, self.snapshot).status_code, 200)
        other = get_user_model().objects.create_user('different-learner', password='learn-test')
        Account.objects.create(user=other)
        another_account = Client()
        with patch('accounts.auth.user_workspace', return_value=nullcontext()):
            self.login(another_account, other.username)
            self.assertIsNone(another_account.get(self.learn_start).context['learn_sync']['snapshot'])
            self.assertEqual(self.save(another_account, None, None).status_code, 200)
        self.assertIsNotNone(self.client.get(self.learn_start).context['learn_sync']['snapshot'])
