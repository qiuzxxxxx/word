import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [('accounts', '0013_supportmessage_admin_reply_supportmessage_is_public_and_more')]

    operations = [
        migrations.CreateModel(
            name='LearnResume',
            fields=[
                ('account', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,
                                                 primary_key=True, serialize=False, to='accounts.account')),
                ('revision', models.UUIDField(editable=False)),
                ('snapshot', models.JSONField(null=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
        ),
    ]
