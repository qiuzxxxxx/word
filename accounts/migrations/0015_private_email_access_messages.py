from django.db import migrations


def keep_email_access_private(apps, schema_editor):
    apps.get_model('accounts', 'SupportMessage').objects.using(schema_editor.connection.alias).filter(
        category='email-access', is_public=True,
    ).update(is_public=False)


class Migration(migrations.Migration):
    dependencies = [('accounts', '0014_learnresume')]
    operations = [migrations.RunPython(keep_email_access_private, migrations.RunPython.noop)]
