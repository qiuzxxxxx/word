from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('accounts', '0016_desktop_sync')]
    operations = [
        migrations.AddField(
            model_name='account',
            name='nickname',
            field=models.CharField(max_length=32, blank=True, default=''),
        ),
    ]
