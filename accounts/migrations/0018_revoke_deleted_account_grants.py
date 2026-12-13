from django.db import migrations
from django.utils import timezone


def revoke_deleted_account_grants(apps, schema_editor):
    alias = schema_editor.connection.alias
    for model in ('UserTokenGrant', 'TokenGrantApplication'):
        apps.get_model('accounts', model).objects.using(alias).filter(account__deleted_at__isnull=False).delete()
    apps.get_model('accounts', 'DesktopSession').objects.using(alias).filter(
        account__deleted_at__isnull=False, revoked_at__isnull=True,
    ).update(revoked_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [('accounts', '0017_account_nickname')]
    operations = [migrations.RunPython(revoke_deleted_account_grants, migrations.RunPython.noop)]
