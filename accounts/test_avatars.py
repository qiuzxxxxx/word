from contextlib import nullcontext
from io import BytesIO
from unittest import SkipTest
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from PIL import Image

if not getattr(settings, 'SERVER_MODE', False):
    raise SkipTest('Avatar tests require the web settings.')

from .avatars import AVATAR_MAX_BYTES, AVATAR_SIZE
from .models import Account, AccountAvatar, SiteState


@override_settings(SECURE_SSL_REDIRECT=False)
class AvatarTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.account = Account.objects.create(user=users.create_user('avatar_learner', password='initial123'))
        cls.viewer = Account.objects.create(user=users.create_user('avatar_viewer', password='initial123'))
        cls.site = SiteState.objects.create(pk=1)

    def setUp(self):
        self.url = reverse('account_avatar')
        workspace = patch('accounts.auth.user_workspace', side_effect=lambda *args: nullcontext())
        self.workspace = workspace.start()
        self.addCleanup(workspace.stop)

    def login(self, account):
        client = Client()
        response = client.post(reverse('owner_login'), {'username': account.user.username, 'password': 'initial123'})
        self.assertEqual(response.status_code, 302)
        return client

    def upload(self, image, kind='JPEG', **options):
        with BytesIO() as buffer:
            image.save(buffer, kind, **options)
            return SimpleUploadedFile('test-photo', buffer.getvalue())

    def image_url(self):
        avatar = AccountAvatar.objects.get(account=self.account)
        return reverse('account_avatar_image', args=[self.account.pk, avatar.version])

    def test_large_photo_is_reencoded_served_and_revalidated(self):
        learner = self.login(self.account)
        image = Image.effect_noise((2100, 1200), 75).convert('RGB')
        exif = Image.Exif()
        exif[274] = 6
        exif[315] = 'source metadata'
        upload = self.upload(image, quality=95, exif=exif)
        self.assertGreater(upload.size, AVATAR_MAX_BYTES)
        self.assertRedirects(learner.post(self.url, {'image': upload}), reverse('account_profile'))

        url = self.image_url()
        self.assertContains(learner.get(reverse('account_profile')), url)
        self.workspace.reset_mock()
        response = learner.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'image/webp')
        self.assertLessEqual(len(response.content), AVATAR_MAX_BYTES)
        self.assertIn('private', response['Cache-Control'])
        self.assertIn('no-cache', response['Cache-Control'])
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        with Image.open(BytesIO(response.content)) as result:
            self.assertEqual(result.format, 'WEBP')
            self.assertEqual(result.size, (AVATAR_SIZE, AVATAR_SIZE))
            self.assertFalse(result.getexif())

        cached = learner.get(url, HTTP_IF_NONE_MATCH=response['ETag'])
        self.assertEqual(cached.status_code, 304)
        self.assertEqual(cached.content, b'')
        self.workspace.assert_not_called()

    def test_other_users_can_only_load_an_opted_in_avatar(self):
        learner = self.login(self.account)
        viewer = self.login(self.viewer)
        learner.post(self.url, {'image': self.upload(Image.new('RGB', (64, 64)), 'PNG')})
        url = self.image_url()
        self.assertEqual(Client().get(url).status_code, 302)
        self.assertEqual(viewer.get(url).status_code, 404)

        self.account.leaderboard_opt_in = True
        self.account.save(update_fields=['leaderboard_opt_in'])
        response = viewer.get(url)
        self.assertEqual(response.status_code, 200)

        self.site.leaderboard_enabled = False
        self.site.save(update_fields=['leaderboard_enabled'])
        self.assertEqual(viewer.get(url, HTTP_IF_NONE_MATCH=response['ETag']).status_code, 404)
        self.assertEqual(learner.get(url).status_code, 200)

        self.site.leaderboard_enabled = True
        self.site.save(update_fields=['leaderboard_enabled'])
        learner.post(reverse('leaderboard'), {'action': 'leave'})
        self.assertEqual(viewer.get(url, HTTP_IF_NONE_MATCH=response['ETag']).status_code, 404)

    def test_bad_input_preserves_previous_avatar_and_replacement_expires_old_url(self):
        learner = self.login(self.account)
        learner.post(self.url, {'image': self.upload(Image.new('RGB', (64, 64)), 'PNG')})
        previous = self.image_url()

        invalid = learner.post(self.url, {'image': SimpleUploadedFile('fake.png', b'<html>not an image</html>')})
        self.assertContains(invalid, '无法读取图片')
        large = learner.post(self.url, {'image': self.upload(Image.new('L', (4100, 4100)), 'PNG')})
        self.assertContains(large, '图片超过 1600 万像素')
        self.assertEqual(self.image_url(), previous)

        learner.post(self.url, {'image': self.upload(Image.new('RGBA', (100, 80), '#9e5548aa'), 'PNG')})
        current = self.image_url()
        self.assertNotEqual(current, previous)
        self.assertEqual(learner.get(previous).status_code, 404)
        learner.post(self.url, {'action': 'remove'})
        self.assertEqual(learner.get(current).status_code, 404)
        self.assertFalse(AccountAvatar.objects.filter(account=self.account).exists())
