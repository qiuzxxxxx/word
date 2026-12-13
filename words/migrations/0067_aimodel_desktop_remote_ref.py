from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('words', '0066_studyrecord_is_imported')]
    operations = [
        migrations.AddField(
            model_name='aimodel',
            name='desktop_remote_ref',
            field=models.CharField(max_length=32, null=True, unique=True, editable=False),
        ),
    ]
