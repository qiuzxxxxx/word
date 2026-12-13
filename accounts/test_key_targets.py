from unittest import SkipTest
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase

if not getattr(settings, 'SERVER_MODE', False):
    raise SkipTest('AI gateway tests require web settings.')

from accounts import control
from accounts.activity import ModelUnavailable
from accounts.ai_gateway import reserve_grant_use, reserve_shared_use
from accounts.models import Account, SharedModel, SharedUsage, UserTokenGrant, UserTokenUsage
from words.models import AIModel
from words.secret_vault import decrypt, encrypt
from words.views import api_ai_models


class KeyTargetTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_superuser(settings.OWNER_USERNAME)
        self.account = Account.objects.create(user=get_user_model().objects.create_user('learner'))
        self.first = 'https://one.example/v1/chat/completions'
        self.second = 'https://two.example/v1/chat/completions'
        self.shared = SharedModel.objects.create(name='shared', model_id='model', endpoint=self.first,
                                                 encrypted_key=encrypt('fixture'))

    def post(self, view, data, *args):
        request = RequestFactory().post('/', data=data, content_type='application/json')
        request.user = self.owner
        return view(request, *args)

    def test_management_and_probe_require_new_key_for_different_site(self):
        data = {'mode': 'preset', 'shared_model_id': self.shared.pk, 'endpoint': self.second}
        self.assertEqual(self.post(control.user_token, data, self.account.pk).status_code, 400)
        with patch('accounts.control.build_opener') as opener:
            self.assertEqual(self.post(control.test_user_token, data, self.account.pk).status_code, 400)
            opener.assert_not_called()
        self.assertEqual(self.post(control.user_token, {**data, 'secret': 'new'}, self.account.pk).status_code, 200)
        grant = UserTokenGrant.objects.get(account=self.account)
        self.assertEqual(decrypt(grant.encrypted_key), 'new')
        self.assertEqual(grant.endpoint, self.second)

    def test_runtime_rejects_mismatched_or_reconfigured_presets_before_billing(self):
        grant = UserTokenGrant.objects.create(account=self.account, shared_model=self.shared, name='g',
                                              model_id='model', endpoint=self.second)
        with patch('accounts.ai_gateway.learner_id', return_value=self.account.pk):
            with self.assertRaises(ModelUnavailable):
                reserve_grant_use(grant.pk, self.second)
            with self.assertRaises(ModelUnavailable):
                reserve_shared_use(self.shared.pk, self.second)
            self.assertFalse(SharedUsage.objects.exists())
            self.assertFalse(UserTokenUsage.objects.exists())
            self.assertEqual(reserve_shared_use(self.shared.pk, 'https://ONE.example:443/other'), 'fixture')

    def test_editing_model_keys_requires_new_secret_on_host_change(self):
        form = control.SharedModelForm({'name': 'shared', 'model_id': 'model', 'endpoint': self.second,
                                        'per_user_daily': 1, 'daily_total': 1}, instance=self.shared)
        self.assertFalse(form.is_valid())
        self.assertIn('secret', form.errors)
        model = AIModel.objects.create(model_id='personal', endpoint=self.first, api_key_encrypted=encrypt('original'))
        data = {'id': model.pk, 'endpoint': self.second, 'model_id': 'personal'}
        self.assertEqual(self.post(api_ai_models, data).status_code, 400)
        model.refresh_from_db()
        self.assertEqual(model.endpoint, self.first)
        self.assertEqual(self.post(api_ai_models, {**data, 'api_key': 'new'}).status_code, 200)
