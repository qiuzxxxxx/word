from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('accounts', '0005_account_announcement_pending_account_welcome_step'),
    ]

    operations = [
        migrations.AddField(
            model_name='account',
            name='leaderboard_opt_in',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='sitestate',
            name='leaderboard_enabled',
            field=models.BooleanField(default=True),
        ),
    ]
