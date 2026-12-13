import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('accounts', '0006_leaderboard_settings'),
    ]

    operations = [
        migrations.CreateModel(
            name='AccountAvatar',
            fields=[
                ('account', models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE, primary_key=True, serialize=False,
                    to='accounts.account',
                )),
                ('version', models.UUIDField(default=uuid.uuid4, editable=False)),
                ('image', models.BinaryField()),
            ],
        ),
    ]
