import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [('accounts', '0015_private_email_access_messages')]

    operations = [
        migrations.CreateModel(
            name='ReviewResume',
            fields=[
                ('account', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,
                                                 primary_key=True, serialize=False, to='accounts.account')),
                ('revision', models.UUIDField(editable=False)),
                ('snapshot', models.JSONField(null=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
        ),
        migrations.CreateModel(
            name='WorkspaceSyncState',
            fields=[
                ('account', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,
                                                 primary_key=True, related_name='sync_state',
                                                 serialize=False, to='accounts.account')),
                ('revision', models.UUIDField(default=uuid.uuid4)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
        ),
        migrations.CreateModel(
            name='DesktopSession',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('jti', models.CharField(max_length=64, unique=True)),
                ('device_name', models.CharField(blank=True, default='', max_length=120)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('last_used_at', models.DateTimeField(auto_now=True)),
                ('revoked_at', models.DateTimeField(blank=True, null=True)),
                ('account', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                              related_name='desktop_sessions', to='accounts.account')),
            ],
            options={
                'indexes': [models.Index(fields=['account', 'revoked_at'], name='accounts_de_account_4097a3_idx')],
            },
        ),
    ]
