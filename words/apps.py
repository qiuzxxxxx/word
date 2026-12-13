from django.apps import AppConfig


def _configure_sqlite(sender, connection, **kwargs):
    if connection.vendor != 'sqlite':
        return
    name = str(connection.settings_dict.get('NAME') or '')
    is_memory = name == ':memory:' or 'mode=memory' in name
    with connection.cursor() as cursor:
        cursor.execute('PRAGMA busy_timeout=10000')
        cursor.execute('PRAGMA temp_store=MEMORY')
        cursor.execute('PRAGMA cache_size=-16000')
        if not is_memory:
            cursor.execute('PRAGMA synchronous=NORMAL')
            if connection.alias == 'default':
                cursor.execute('PRAGMA journal_mode=WAL')


class WordsConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'words'

    def ready(self):
        from django.db.backends.signals import connection_created

        connection_created.connect(_configure_sqlite, dispatch_uid='words_sqlite_pragmas')
