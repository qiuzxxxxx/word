from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('words', '0065_aimodel_grant_id')]
    operations = [
        migrations.AddField(model_name='studyrecord', name='is_imported', field=models.BooleanField(default=False)),
    ]
