"""Exercise the protected desktop service against an isolated copy of the web application."""

import argparse
from contextlib import contextmanager, closing
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlencode
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener
from uuid import uuid4


@contextmanager
def running(args, *, cwd, log, env=None):
    with log.open('wb') as output:
        child = subprocess.Popen(args, cwd=cwd, env=env, stdout=output, stderr=output)
        try:
            yield child
        finally:
            if child.poll() is None:
                subprocess.run(['taskkill', '/PID', str(child.pid), '/T', '/F'],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                child.wait(timeout=10)


class Site:
    def __init__(self, origin):
        self.origin = origin
        self.cookies = CookieJar()
        self.http = build_opener(HTTPCookieProcessor(self.cookies))

    def request(self, path, data=None, *, form=False):
        headers = {}
        if data is not None:
            token = next((cookie.value for cookie in self.cookies if cookie.name == 'csrftoken'), '')
            headers = {'X-CSRFToken': token,
                       'Content-Type': 'application/x-www-form-urlencoded' if form else 'application/json'}
            data = (urlencode(data) if form else json.dumps(data)).encode('utf-8')
        with self.http.open(Request(self.origin + path, data=data, headers=headers), timeout=70) as response:
            return response.read()

    def json(self, path, data=None):
        return json.loads(self.request(path, data))


def wait_ready(site, path, child, timeout=130):
    deadline = time.monotonic() + timeout
    while child.poll() is None and time.monotonic() < deadline:
        try:
            return site.request(path)
        except OSError:
            time.sleep(0.4)
    raise RuntimeError(f'{site.origin}{path} did not start (exit status {child.poll()})')


def wait_for_sync(predicate, message, timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.4)
    raise AssertionError(message)


def first_word(db):
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as connection:
        return connection.execute('SELECT id, word FROM words_word ORDER BY id LIMIT 1').fetchone()


def word_id(db, word):
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as connection:
        return connection.execute('SELECT id FROM words_word WHERE word = ?', [word]).fetchone()[0]


def checkpoint_payload(previous, word_id):
    return {'previous': previous, 'revision': str(uuid4()), 'snapshot': {
        'queue': [[word_id, 0]], 'index': 0, 'mode': 'sequential', 'checkMode': 'none',
        'gateRepeats': 1, 'gateInterleave': 0, 'counts': {'mastered': 0, 'unknown': 0},
        'gateDoneIds': [], 'gateWrongIds': [], 'gateCountedAs': {},
        'position': {'stage': 0, 'round': 1, 'wrong': 0, 'clean': True, 'checked': False},
    }}


def verify(web, desktop, cloud_data, local_data, web_log):
    credentials = {'username': 'cs', 'password': '123456'}
    web.request('/login/')
    web.request('/login/', credentials, form=True)
    learner_db = next((cloud_data / 'learners').glob('*.sqlite3'))
    web_id, word = first_word(learner_db)
    local_id = word_id(local_data / 'db.sqlite3', word)
    local_note = f'/api/note/{local_id}/'
    web_note = f'/api/note/{web_id}/'
    assert desktop.json(local_note, {'content': 'offline note'})['success']
    assert web.json(web_note, {'content': 'web note'})['success']
    assert web.json(f'/api/mark/mastered/{web_id}/', {})['success']
    web_review = checkpoint_payload(None, web_id)
    assert web.json('/api/review-resume/', web_review)['success']
    web_learn = checkpoint_payload(None, web_id)
    assert web.json('/api/learn-resume/', web_learn)['success']
    model_key = 'fixture-key-used-only-in-test'
    assert web.json('/api/ai-models/', {
        'provider': 'custom', 'model_id': 'fixture-model', 'base_url': 'https://provider.example/v1',
        'api_key': model_key,
    })['success']

    signin = {'server_mode': 'developer', 'server_url': web.origin, **credentials}
    status = desktop.json('/api/desktop-cloud/login/', signin)
    assert status['connected'] and status['user']['username'] == 'cs', status
    def desktop_cloud_calls():
        return [line for line in web_log.read_text(encoding='utf-8', errors='replace').splitlines()
                if ' /api/desktop/' in line]

    after_login = desktop_cloud_calls()
    assert b'cloudLogoutBtn' in desktop.request('/account/')
    assert b'grantProgramSection' not in desktop.request('/settings/')
    assert b'topMessageBtn' not in desktop.request('/')
    account_db = next((local_data / 'cloud_learners').glob('*_*.sqlite3'))
    account_id = word_id(account_db, word)
    account_note = f'/api/note/{account_id}/'
    assert desktop.json(account_note)['content'] == 'web note'
    with closing(sqlite3.connect(account_db)) as db:
        assert db.execute('SELECT COUNT(*) FROM words_studyrecord WHERE word_id=?', [account_id]).fetchone()[0] == 1
    assert web_review['revision'].encode() in desktop.request('/review/session/?resume=1')
    assert web_learn['revision'].encode() in desktop.request('/learn/session/?resume=1')
    assert not status['use_web_models']
    assert not any(m.get('is_remote') for m in desktop.json('/api/ai-models/')['models'])
    # Slow first-run provisioning can overlap with the scheduled status check.
    page_calls = desktop_cloud_calls()[len(after_login):]
    assert all(any(endpoint in line for endpoint in (
        'GET /api/desktop/me/?sync_only=1',
        'GET /api/desktop/learn-resume/?word_keys=1&known_revision=',
        'GET /api/desktop/review-resume/?word_keys=1&known_revision=',
    )) for line in page_calls), page_calls

    enabled = desktop.json('/api/desktop-cloud/ai/', {'enabled': True})
    assert enabled['enabled'] and enabled['model_count'] == 1
    remote = next(m for m in desktop.json('/api/ai-models/')['models'] if m.get('is_remote'))
    assert remote['model_id'] == 'fixture-model' and not remote['has_key']
    with closing(sqlite3.connect(account_db)) as db:
        row = db.execute(
            'SELECT api_key, api_key_encrypted, base_url FROM words_aimodel WHERE id=?', [remote['id']],
        ).fetchone()
        assert row == ('', '', '')
    assert desktop.json('/api/desktop-cloud/ai/', {'enabled': False})['success']
    assert not any(m.get('is_remote') for m in desktop.json('/api/ai-models/')['models'])
    try:
        desktop.json('/api/ai/test/', {'model_id': remote['id']})
    except HTTPError as error:
        assert error.code == 400
    else:
        raise AssertionError('A web model was usable after opt-out')
    ai_calls = [line for line in desktop_cloud_calls() if '/api/desktop/ai/' in line]
    assert len(ai_calls) == 1 and 'GET /api/desktop/ai/access/' in ai_calls[0]
    print('Desktop opt-in loaded the web model catalog without copying credentials.', flush=True)

    desktop_name = '晨读测试'
    assert desktop.json('/api/desktop-cloud/nickname/', {'nickname': desktop_name})['nickname'] == desktop_name
    assert desktop_name.encode() in web.request('/my/')
    web_name = '晚读测试'
    assert web.request('/my/', {'nickname': web_name}, form=True)
    assert desktop.json('/api/desktop-cloud/sync/', {'strategy': 'auto'})['success']
    assert web_name.encode() in desktop.request('/account/')
    print('Both clients updated and displayed the same account nickname.', flush=True)
    desktop_review = checkpoint_payload(web_review['revision'], account_id)
    assert desktop.json('/api/review-resume/', desktop_review)['queued']
    desktop_learn = checkpoint_payload(web_learn['revision'], account_id)
    assert desktop.json('/api/learn-resume/', desktop_learn)['queued']
    wait_for_sync(lambda: desktop_review['revision'].encode() in web.request('/review/session/?resume=1'),
                  'Desktop review checkpoint did not sync automatically')
    wait_for_sync(lambda: desktop_learn['revision'].encode() in web.request('/learn/session/?resume=1'),
                  'Desktop learning checkpoint did not sync automatically')
    unchanged_start = len(desktop_cloud_calls())
    assert desktop.json('/api/desktop-cloud/sync/', {'strategy': 'auto'})['success']
    unchanged_calls = desktop_cloud_calls()[unchanged_start:]
    assert unchanged_calls
    assert all('/sync/pull/' not in line and '/sync/push/' not in line for line in unchanged_calls)
    print('Existing web account logged in and pulled a web note into its desktop workspace.', flush=True)
    print('Both learning and review checkpoints transferred in both directions.', flush=True)

    assert desktop.json(account_note, {'content': 'desktop note'})['success']
    assert desktop.json(f'/api/mark/unknown/{account_id}/', {})['success']
    wait_for_sync(lambda: web.json(web_note)['content'] == 'desktop note',
                  'Desktop note did not upload automatically')
    with closing(sqlite3.connect(learner_db)) as db:
        assert db.execute('SELECT COUNT(*) FROM words_studyrecord WHERE word_id=?', [web_id]).fetchone()[0] == 2
        assert db.execute('SELECT is_imported FROM words_studyrecord WHERE word_id=? ORDER BY id',
                          [web_id]).fetchall() == [(0,), (1,)]
    assert web.json(web_note, {'content': 'later web note'})['success']
    wait_for_sync(lambda: desktop.json(account_note)['content'] == 'later web note',
                  'Cloud note did not download during a periodic check')
    print('Desktop edits reached the web and new web edits returned to the desktop.', flush=True)

    assert web.json(web_note, {'content': 'cloud wins'})['success']
    assert desktop.json(account_note, {'content': 'local conflict'})['success']
    try:
        desktop.json('/api/desktop-cloud/sync/', {'strategy': 'auto'})
    except HTTPError as error:
        assert error.code == 409
    else:
        raise AssertionError('Expected a sync conflict')
    assert web.json(web_note)['content'] == 'cloud wins'
    assert desktop.json('/api/desktop-cloud/sync/', {'strategy': 'pull'})['success']
    assert desktop.json(account_note)['content'] == 'cloud wins'
    assert list((local_data / 'backups').glob('*.sqlite3'))

    assert desktop.json(account_note, {'content': 'pending across logout'})['success']
    before_logout = desktop_cloud_calls()
    assert desktop.json('/api/desktop-cloud/logout/', {})['success']
    assert desktop.json(local_note)['content'] == 'offline note'
    assert desktop_cloud_calls() == before_logout
    assert web.json(web_note)['content'] == 'cloud wins'
    assert desktop.json('/api/desktop-cloud/login/', signin)['success']
    assert desktop.json(account_note)['content'] == 'pending across logout'
    assert desktop.json('/api/desktop-cloud/sync/', {'strategy': 'auto'})['success']
    assert web.json(web_note)['content'] == 'pending across logout'
    print('Logging out restored the offline workspace and preserved cloud data.', flush=True)


def free_port():
    with socket.socket() as free:
        free.bind(('127.0.0.1', 0))
        return free.getsockname()[1]


def serve_test_desktop(data, port, bootstrap_file):
    root = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(root))
    os.environ['DJANGO_SETTINGS_MODULE'] = 'vocab_project.settings'
    os.environ['DJANGO_SECRET_KEY'] = token_urlsafe(50)
    import django
    from django.conf import settings
    from django.contrib.staticfiles.handlers import StaticFilesHandler
    from django.core.management import call_command
    from django.core.wsgi import get_wsgi_application
    from waitress import serve
    from window_access import WindowAccess

    settings.DATA_DIR = data
    settings.BACKUP_DIR = data / 'backups'
    for alias in ('default', 'cloud'):
        settings.DATABASES[alias]['NAME'] = data / 'db.sqlite3'
    django.setup()
    call_command('migrate', interactive=False, verbosity=0)
    call_command('import_words', str(root / 'data' / 'hongbaoshu.json'), skip_ai=True, verbosity=0)
    from words.desktop_cloud import start_cloud_sync
    start_cloud_sync()
    access = WindowAccess()
    bootstrap_file.write_text(access.start_path, encoding='ascii')
    serve(access.protect(StaticFilesHandler(get_wsgi_application())), host='127.0.0.1', port=port)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serve-test', nargs=3, metavar=('DATA_DIR', 'PORT', 'BOOTSTRAP'), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve_test:
        directory, port, bootstrap = args.serve_test
        serve_test_desktop(Path(directory), int(port), Path(bootstrap))
        return

    root = Path(__file__).resolve().parent.parent
    web_port = free_port()
    desktop_port = free_port()
    staging = root / 'dist'
    staging.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix='双端同步验收-', dir=staging, ignore_cleanup_errors=True) as name:
        test = Path(name)
        web_data = test / 'web-data'
        desktop_dir = test / '桌面'
        desktop_dir.mkdir()
        web_log, desktop_log = test / 'web.log', test / 'desktop.log'
        bootstrap_file = test / 'bootstrap'
        env = {**os.environ, 'LEXIZX_LOCAL_WEB_DIR': str(web_data)}
        web = Site(f'http://127.0.0.1:{web_port}')
        desktop = Site(f'http://127.0.0.1:{desktop_port}')
        web_cmd = [sys.executable, '-u', 'manage.py', 'runserver', f'127.0.0.1:{web_port}',
                   '--noreload', '--settings=vocab_project.local_web_settings']
        try:
            with running(web_cmd, cwd=root, env=env, log=web_log) as web_process:
                wait_ready(web, '/healthz/', web_process)
                desktop_cmd = [sys.executable, '-u', str(Path(__file__).resolve()), '--serve-test',
                               str(desktop_dir), str(desktop_port), str(bootstrap_file)]
                with running(desktop_cmd, cwd=root, env=env, log=desktop_log) as desktop_process:
                    deadline = time.monotonic() + 60
                    while not bootstrap_file.exists():
                        if desktop_process.poll() is not None or time.monotonic() >= deadline:
                            raise RuntimeError('The protected desktop service did not start')
                        time.sleep(0.1)
                    bootstrap = bootstrap_file.read_text(encoding='ascii')
                    wait_ready(desktop, bootstrap, desktop_process)
                    desktop.request('/')
                    bootstrap_file.unlink()
                    try:
                        Site(desktop.origin).request('/account/')
                    except HTTPError as error:
                        assert error.code == 403
                    else:
                        raise AssertionError('Anonymous local client was accepted')
                    verify(web, desktop, web_data, desktop_dir, web_log)
        except Exception:
            for log in (web_log, desktop_log):
                if log.exists():
                    print(log.read_text(encoding='utf-8', errors='replace')[-4000:])
            raise


if __name__ == '__main__':
    main()
