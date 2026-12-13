from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [('accounts', '0020_account_presence')]

    operations = [
        migrations.AddField(
            model_name='sitestate',
            name='registration_open',
            field=models.BooleanField(default=True),
        ),
    ]
