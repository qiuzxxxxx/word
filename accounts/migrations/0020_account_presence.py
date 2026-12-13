from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [('accounts', '0019_worn_achievement_revision')]

    operations = [
        migrations.AddField(
            model_name='account', name='web_last_seen_at',
            field=models.DateTimeField(blank=True, db_index=True, null=True),
        ),
        migrations.AlterField(
            model_name='desktopsession', name='last_used_at',
            field=models.DateTimeField(auto_now=True, db_index=True),
        ),
    ]
