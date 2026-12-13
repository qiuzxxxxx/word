"""Desktop client cloud sync, workspace isolation, and server proxy."""

import gzip
import hashlib
import http.client
import io
import json
import logging
import shutil
import sqlite3
import threading
from time import monotonic
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from re import fullmatch
from tempfile import NamedTemporaryFile
from uuid import UUID

from django.conf import settings
from django.core.management import call_command
from django.db import DEFAULT_DB_ALIAS, close_old_connections, connections, transaction
from django.utils import timezone

from accounts.workspaces import learning_db, learning_file

logger = logging.getLogger(__name__)

DEFAULT_CLOUD_SERVER = 'https://word.qzx1028.space'
CLOUD_ALIAS = 'cloud'
SYNC_INTERVAL_SECONDS = 30
EDIT_SYNC_DELAY_SECONDS = 2.5
_AVATAR_MAX_BYTES = 24 * 1024

_SESSION_LOCK = threading.RLock()
_SYNC_LOCK = threading.RLock()
_WORKSPACE_LOCK = threading.RLock()
_SYNC_WAKE = threading.Condition()
_next_edit_sync = None
_sync_worker = None
_MIGRATED_DBS = set()
_SYNC_IN_PROGRESS = False
_SYNC_CONNECTION = ContextVar('desktop_sync_connection', default=False)
_AI_ENDPOINTS = {('GET', '/api/desktop/ai/access/'), ('POST', '/api/desktop/ai/proxy/')}
_ai_ticket = None
_SYNC_ENDPOINTS = {
    ('POST', '/api/desktop/login/'),
    ('GET', '/api/desktop/me/'),
    ('POST', '/api/desktop/nickname/'),
    ('GET', '/api/desktop/sync/pull/'),
    ('POST', '/api/desktop/sync/push/'),
    ('GET', '/api/desktop/learn-resume/'),
    ('POST', '/api/desktop/learn-resume/'),
    ('GET', '/api/desktop/review-resume/'),
    ('POST', '/api/desktop/review-resume/'),
}


@contextmanager
def _sync_connection():
    with _SYNC_LOCK:
        token = _SYNC_CONNECTION.set(True)
        try:
            yield
        finally:
            _SYNC_CONNECTION.reset(token)


def _session_path():
    return Path(settings.DATA_DIR) / 'cloud_session.json'


def _cloud_learners_dir():
    d = Path(settings.DATA_DIR) / 'cloud_learners'
    d.mkdir(parents=True, exist_ok=True)
    return d


def normalize_server_url(raw):
    url = (raw or DEFAULT_CLOUD_SERVER).strip().rstrip('/')
    if not url:
        url = DEFAULT_CLOUD_SERVER
    parsed = urllib.parse.urlsplit(url)
    if (not parsed.hostname or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or parsed.scheme not in ('http', 'https')):
        raise ValueError('请输入有效的服务器地址')
    if parsed.scheme == 'http' and parsed.hostname not in ('localhost', '127.0.0.1', '::1'):
        raise ValueError('线上服务器须使用 HTTPS，本机调试可使用 HTTP')
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError('服务器端口无效') from exc
    return f'{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip("/")}'


def _protect_token(token, server_url, account_id):
    if not token:
        return ''
    from words.secret_vault import encrypt
    return encrypt(json.dumps({'token': token, 'server_url': server_url, 'account_id': account_id}))


def _unprotect_token(envelope, server_url, account_id):
    if not envelope:
        return ''
    try:
        from words.secret_vault import decrypt
        protected = decrypt(envelope)
    except Exception:
        return ''
    try:
        payload = json.loads(protected)
    except ValueError:
        # Existing sessions lacked an authenticated server address.
        return protected if server_url == DEFAULT_CLOUD_SERVER else ''
    if (not isinstance(payload, dict) or payload.get('server_url') != server_url
            or payload.get('account_id') != account_id or not isinstance(payload.get('token'), str)):
        return ''
    return payload['token']


def read_cloud_session():
    if getattr(settings, 'SERVER_MODE', False):
        return None
    path = _session_path()
    with _SESSION_LOCK:
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if (not isinstance(data, dict) or not isinstance(data.get('user'), dict)
                    or type(data['user'].get('id')) is not int or data['user']['id'] <= 0
                    or not isinstance(data.get('server_url'), str) or not data.get('token_enc')):
                return None
            return data
        except Exception:
            return None


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix='.cloud-', delete=False, mode='w', encoding='utf-8') as fh:
            tmp = Path(fh.name)
            json.dump(data, fh, ensure_ascii=False, indent=2)
        tmp.replace(path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _read_json(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_cloud_session(data):
    global _ai_ticket
    with _SESSION_LOCK:
        if _ai_ticket and (not data.get('use_web_models') or _ai_ticket[0] != data.get('token_enc')):
            _ai_ticket = None
        _write_json(_session_path(), data)


def clear_cloud_session():
    global _ai_ticket
    with _SESSION_LOCK:
        _ai_ticket = None
        _session_path().unlink(missing_ok=True)


def _update_session_fields(**updates):
    with _SESSION_LOCK:
        sess = read_cloud_session()
        if not sess:
            return None
        sess.update(updates)
        _write_cloud_session(sess)
        return sess


def get_cloud_token():
    sess = read_cloud_session()
    if not sess:
        return '', ''
    server_url = sess.get('server_url') or DEFAULT_CLOUD_SERVER
    account_id = (sess.get('user') or {}).get('id')
    return server_url, _unprotect_token(sess.get('token_enc') or '', server_url, account_id)


def cloud_status_summary():
    sess = read_cloud_session()
    if not sess:
        return {
            'connected': False,
            'use_web_models': False,
            'server_url': DEFAULT_CLOUD_SERVER,
            'user': None,
            'site': {'leaderboard_enabled': False},
            'dirty': False,
            'dirty_count': 0,
            'conflict': False,
            'syncing': False,
            'last_sync_at': '',
            'last_error': '',
            'unread_message_count': 0,
            'announcements': [],
        }
    checkpoints_pending = sum(
        bool(_read_json(_checkpoint_path(sess, session)).get('pending')) for session in ('learn', 'review')
    )
    return {
        'connected': True,
        'use_web_models': sess.get('use_web_models') is True,
        'server_url': sess.get('server_url') or DEFAULT_CLOUD_SERVER,
        'user': sess.get('user'),
        'site': sess.get('site') or {'leaderboard_enabled': True},
        'dirty': bool(sess.get('dirty', False) or checkpoints_pending),
        'dirty_count': int(sess.get('dirty_count', 0)) + checkpoints_pending,
        'conflict': bool(sess.get('conflict', False)),
        'syncing': _SYNC_IN_PROGRESS,
        'synced_revision': sess.get('synced_revision', ''),
        'server_revision': sess.get('server_revision', ''),
        'last_sync_at': sess.get('last_sync_at', ''),
        'last_error': sess.get('last_error', ''),
        'unread_message_count': int(sess.get('unread_message_count', 0)),
        'announcements': sess.get('announcements') or [],
    }


def cloud_workspace_path(server_url, user_id):
    server_hash = hashlib.sha256((server_url or DEFAULT_CLOUD_SERVER).encode('utf-8')).hexdigest()[:10]
    return _cloud_learners_dir() / f'{server_hash}_{int(user_id)}.sqlite3'


def _ensure_template_db():
    tpl = _cloud_learners_dir() / 'template.sqlite3'
    if tpl.is_file():
        if str(tpl) not in _MIGRATED_DBS:
            with learning_file(tpl, alias=CLOUD_ALIAS):
                call_command('migrate', database=CLOUD_ALIAS, interactive=False, verbosity=0)
            _MIGRATED_DBS.add(str(tpl))
        return tpl

    tmp = _cloud_learners_dir() / '.creating-template.sqlite3'
    tmp.unlink(missing_ok=True)
    with learning_file(tmp, alias=CLOUD_ALIAS):
        call_command('migrate', database=CLOUD_ALIAS, interactive=False, verbosity=0)
        call_command('import_exam_questions', verbosity=0)
        call_command('import_cet6_translations', verbosity=0)
        hongbao = Path(settings.BASE_DIR) / 'data' / 'hongbaoshu.json'
        if hongbao.is_file():
            call_command('import_words', str(hongbao), skip_ai=True, verbosity=0)
        from words.achievements import init_default_achievements
        from words.models import UserSettings
        init_default_achievements()
        UserSettings.get_settings()
    connections[CLOUD_ALIAS].close()
    tmp.replace(tpl)
    _MIGRATED_DBS.add(str(tpl))
    return tpl


def provision_cloud_workspace(server_url, user_id):
    path = cloud_workspace_path(server_url, user_id)
    if not path.is_file():
        tpl = _ensure_template_db()
        with NamedTemporaryFile(dir=path.parent, prefix='.creating-ws-', delete=False) as fh:
            tmp = Path(fh.name)
        try:
            shutil.copyfile(tpl, tmp)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
    if str(path) not in _MIGRATED_DBS:
        with learning_file(path, alias=CLOUD_ALIAS):
            call_command('migrate', database=CLOUD_ALIAS, interactive=False, verbosity=0)
        _MIGRATED_DBS.add(str(path))
    return path


@contextmanager
def cloud_workspace_context(sess=None):
    if sess is None:
        sess = read_cloud_session()
    if not sess or getattr(settings, 'SERVER_MODE', False):
        yield
        return
    user = sess.get('user') or {}
    uid = user.get('id')
    if not uid:
        yield
        return
    path = provision_cloud_workspace(sess.get('server_url') or DEFAULT_CLOUD_SERVER, uid)
    with learning_file(path, alias=CLOUD_ALIAS):
        yield


def _http_request(method, server_url, path, *, token='', json_body=None, gzip_body=False,
                  timeout=20, ai_call=False, ai_ticket='', avatar_call=False):
    target = (method, path.partition('?')[0])
    if avatar_call:
        allowed = bool(token and method == 'GET' and fullmatch(
            r'/api/desktop/avatars/[1-9][0-9]*/[0-9a-f-]{36}\.webp', path,
        ))
    elif ai_call:
        allowed = target in _AI_ENDPOINTS
    else:
        allowed = _SYNC_CONNECTION.get() and target in _SYNC_ENDPOINTS
    if not allowed:
        raise OSError('桌面端请求超出授权范围')
    url = normalize_server_url(server_url) + path
    headers = {
        'Accept': 'image/webp' if avatar_call else 'application/json',
        'Accept-Encoding': 'gzip',
        'User-Agent': f'LexizxDesktop/{getattr(settings, "APP_VERSION", "1.1.0")}',
    }
    if token:
        headers['Authorization'] = f'Bearer {token}'
    if ai_call and ai_ticket:
        headers['X-Desktop-AI-Ticket'] = ai_ticket
    body_bytes = None
    if json_body is not None:
        raw = json.dumps(json_body, ensure_ascii=False).encode('utf-8')
        headers['Content-Type'] = 'application/json; charset=utf-8'
        if gzip_body:
            body_bytes = gzip.compress(raw, compresslevel=6)
            headers['Content-Encoding'] = 'gzip'
        else:
            body_bytes = raw

    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
    limit = _AVATAR_MAX_BYTES if avatar_call else (6 if ai_call else 50) * 1024 * 1024
    with _DESKTOP_HTTP.open(req, timeout=timeout) as resp:
        if avatar_call and resp.headers.get_content_type() != 'image/webp':
            raise ValueError('服务器未返回 WebP 头像')
        raw_resp = resp.read(limit + 1)
        encoding = (resp.headers.get('Content-Encoding') or '').lower()
        if encoding == 'gzip':
            with gzip.GzipFile(fileobj=io.BytesIO(raw_resp)) as compressed:
                raw_resp = compressed.read(limit + 1)
        if len(raw_resp) > limit:
            raise OSError('服务器响应超出大小限制')
        return resp.status, dict(resp.headers), raw_resp


class _NoDesktopRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_DESKTOP_HTTP = urllib.request.build_opener(_NoDesktopRedirect())
_LOCAL_MODEL_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoDesktopRedirect())


def fetch_cloud_avatar():
    session = read_cloud_session()
    if not session:
        return None
    user = session['user']
    version = user.get('avatar_version')
    if not isinstance(version, str) or not version:
        return None
    server = session['server_url']
    account_id = user['id']
    try:
        path = f'/api/desktop/avatars/{account_id}/{UUID(version)}.webp'
        token = _unprotect_token(session['token_enc'], server, account_id)
        if not token:
            return None
        status, _, image = _http_request('GET', server, path, token=token, timeout=5, avatar_call=True)
    except urllib.error.HTTPError as exc:
        exc.close()
        return None
    except (OSError, ValueError, EOFError, http.client.HTTPException):
        return None
    return image if status == 200 else None


def is_local_model_url(url):
    try:
        parsed = urllib.parse.urlsplit(url)
        return (parsed.scheme in ('http', 'https')
                and parsed.hostname in ('127.0.0.1', 'localhost', '::1')
                and parsed.username is None and parsed.password is None)
    except ValueError:
        return False


def open_local_model_request(request, timeout):
    if not is_local_model_url(request.full_url):
        message = '本机模型需使用回环地址。网页模型可在「我的账号」开启。'
        raise urllib.error.HTTPError(request.full_url, 400, message, {}, io.BytesIO(message.encode('utf-8')))
    return _LOCAL_MODEL_HTTP.open(request, timeout=timeout)


def web_ai_enabled():
    if learning_db() != CLOUD_ALIAS:
        return False
    return (read_cloud_session() or {}).get('use_web_models') is True


def _web_ai_account(session):
    server = session.get('server_url') or DEFAULT_CLOUD_SERVER
    token = _unprotect_token(session.get('token_enc', ''), server, (session.get('user') or {}).get('id'))
    if not token:
        raise ValueError('请先登录云端账号')
    return server, token


def _request_web_ai_ticket(server, token, *, catalog=False):
    path = '/api/desktop/ai/access/' + ('' if catalog else '?ticket_only=1')
    started_at = monotonic()
    _, _, raw = _http_request('GET', server, path, token=token, timeout=8, ai_call=True)
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError('网页模型授权格式无效')
    ticket = result.get('ticket')
    expires = result.get('expires_in')
    if not isinstance(ticket, str) or not fullmatch(r'[a-zA-Z0-9._:-]{1,2048}', ticket):
        raise ValueError('网页模型授权格式无效')
    if type(expires) is not int or not 15 < expires <= 300:
        raise ValueError('网页模型授权有效期无效')
    return ticket, started_at + expires - 10, result.get('models')


def _web_ai_catalog(items):
    if not isinstance(items, list):
        raise ValueError('网页模型列表格式无效')
    models = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError('网页模型列表格式无效')
        ref, name, model_id = (item.get(k) for k in ('ref', 'name', 'model_id'))
        if (not isinstance(ref, str) or not fullmatch(r'(personal|shared|grant):[1-9][0-9]{0,18}', ref)
                or not isinstance(name, str) or len(name) > 100
                or not isinstance(model_id, str) or not 0 < len(model_id) <= 100
                or type(item.get('vision')) is not bool):
            raise ValueError('网页模型列表格式无效')
        models[ref] = {
            'display_name': name, 'model_id': model_id, 'vision': item['vision'],
            'provider': 'custom', 'base_url': '', 'endpoint': '',
            'api_key': '', 'api_key_encrypted': '', 'enabled': True,
        }
    return models


def set_web_ai_enabled(enabled):
    global _ai_ticket
    if not enabled:
        with _WORKSPACE_LOCK, _SESSION_LOCK:
            if not _update_session_fields(use_web_models=False):
                raise ValueError('请先登录云端账号')
        return 0

    session = read_cloud_session() or {}
    server, token = _web_ai_account(session)
    ticket, expires, items = _request_web_ai_ticket(server, token, catalog=True)
    models = _web_ai_catalog(items)

    from words.models import AIModel

    with _WORKSPACE_LOCK, _SESSION_LOCK:
        current = read_cloud_session() or {}
        if current.get('token_enc') != session.get('token_enc'):
            raise ValueError('云端账号已切换，请重试')
        with cloud_workspace_context(current), transaction.atomic(using=CLOUD_ALIAS):
            remote = AIModel.objects.exclude(desktop_remote_ref=None)
            remote.exclude(desktop_remote_ref__in=models).update(enabled=False)
            for ref, values in models.items():
                remote.update_or_create(desktop_remote_ref=ref, defaults=values)
        _update_session_fields(use_web_models=True)
        _ai_ticket = (session['token_enc'], ticket, expires)
    return len(models)


def open_web_ai_request(ref, payload, timeout):
    global _ai_ticket
    session = read_cloud_session() or {}
    path = '/api/desktop/ai/proxy/'
    if learning_db() != CLOUD_ALIAS or session.get('use_web_models') is not True:
        message = '请在「我的账号」开启网页 AI 模型'
        raise urllib.error.HTTPError(path, 403, message, {}, io.BytesIO(message.encode()))
    try:
        server, token = _web_ai_account(session)
        with _SESSION_LOCK:
            cached = _ai_ticket
        binding = session['token_enc']
        if cached and cached[0] == binding and cached[2] > monotonic():
            ticket = cached[1]
        else:
            ticket, expires, _ = _request_web_ai_ticket(server, token)
            with _SESSION_LOCK:
                _ai_ticket = (binding, ticket, expires)
        status, headers, raw = _http_request(
            'POST', server, path, token=token, ai_ticket=ticket,
            json_body={'ref': ref, 'payload': payload, 'timeout': timeout},
            timeout=timeout + 5, ai_call=True,
        )
    except urllib.error.HTTPError as exc:
        with exc:
            if exc.code in (401, 403):
                with _SESSION_LOCK:
                    _ai_ticket = None
                message = '网页模型授权已失效，请检查网页登录状态并刷新模型'
            elif exc.code == 429:
                message = '该网页模型的今日额度已用完'
            elif exc.code == 404:
                message = '网页模型已移除或服务器尚未更新，请检查后刷新模型'
            else:
                message = '网页模型请求失败，请在网页端检查模型配置后重试'
            raise urllib.error.HTTPError(path, exc.code, message, {}, io.BytesIO(message.encode())) from None
    except (OSError, ValueError, RecursionError, http.client.HTTPException) as exc:
        raise urllib.error.URLError('无法连接网页模型服务，请检查网络或稍后重试') from exc
    response = io.BytesIO(raw)
    response.status = status
    response.headers = headers
    return response


def _parse_json_error(http_err):
    try:
        raw = http_err.read(65536)
        if (http_err.headers.get('Content-Encoding') or '').lower() == 'gzip':
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as compressed:
                raw = compressed.read(65537)
        if len(raw) > 65536:
            raise ValueError
        data = json.loads(raw.decode('utf-8', 'ignore'))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {'error': f'服务器返回 HTTP {http_err.code}'}


def cloud_api_json(method, path, payload=None, *, timeout=15):
    server_url, token = get_cloud_token()
    if not token:
        return 401, {'error': '请先登录云端账号'}
    try:
        status, _, raw = _http_request(method, server_url, path, token=token, json_body=payload, timeout=timeout)
        data = json.loads(raw.decode('utf-8')) if raw else {}
        if not isinstance(data, dict):
            raise ValueError
        return status, data
    except urllib.error.HTTPError as exc:
        err_data = _parse_json_error(exc)
        if exc.code == 401:
            _update_session_fields(last_error=err_data.get('error') or '云端登录凭证已失效，请重新登录')
        return exc.code, err_data
    except (urllib.error.URLError, OSError, EOFError, TimeoutError, http.client.HTTPException) as exc:
        reason = getattr(exc, 'reason', None) or str(exc)
        return 503, {'error': f'无法连接云端服务器：{reason}'}
    except (ValueError, RecursionError):
        return 502, {'error': '服务器返回的数据格式无效'}


def _remember_cloud_profile(data, token_enc):
    updates = {}
    nickname = data.get('nickname')
    if isinstance(nickname, str) and len(nickname) <= 32:
        updates['nickname'] = nickname
    version = data.get('avatar_version')
    if isinstance(version, str):
        try:
            updates['avatar_version'] = str(UUID(version)) if version else ''
        except ValueError:
            pass
    with _SESSION_LOCK:
        session = read_cloud_session()
        if (session and session['token_enc'] == token_enc
                and any(session['user'].get(key, '') != value for key, value in updates.items())):
            session['user'].update(updates)
            _write_cloud_session(session)


def set_cloud_nickname(nickname):
    with _sync_connection():
        session = read_cloud_session()
        if not session:
            return 401, {'error': '请先登录账号'}
        status, result = cloud_api_json('POST', '/api/desktop/nickname/', {'nickname': nickname}, timeout=8)
        if status == 200 and result.get('success') is True:
            _remember_cloud_profile(result, session['token_enc'])
        return status, result


def checkpoint_request(method, session, payload=None):
    from words.learn_resume import remap_checkpoint
    from words.models import Word

    path = _checkpoint_path(read_cloud_session(), session)
    state = _read_json(path)
    current = state.get('pending') or state.get('remote') or {}
    if method == 'POST':
        if payload['revision'] == current.get('revision'):
            return 200, {'success': True, 'queued': True}
        if payload.get('previous') != current.get('revision'):
            return 409, {'error': '学习断点已更新，请重新打开续学页面'}
        snapshot = payload['snapshot']
        if snapshot:
            ids = {word_id for word_id, _ in snapshot['queue']}
            names = dict(Word.objects.filter(pk__in=ids).values_list('pk', 'word'))
            if ids - names.keys():
                return 400, {'error': '续学队列中有已删除的词汇'}
            snapshot = remap_checkpoint(snapshot, names)
        _write_json(path, {**state, 'pending': {
            'previous': (state.get('remote') or {}).get('revision'),
            'revision': payload['revision'],
            'snapshot': snapshot,
            'word_keys': True,
            'ts': int(timezone.now().timestamp() * 1000),
        }})
        _schedule_edit_sync()
        return 200, {'success': True, 'queued': True}

    snapshot = current.get('snapshot')
    if snapshot:
        names = {name for name, _ in snapshot['queue']}
        ids = dict(Word.objects.filter(word__in=names).values_list('word', 'pk'))
        snapshot = remap_checkpoint(snapshot, ids) if names <= ids.keys() else None
    return 200, {'revision': current.get('revision'), 'snapshot': snapshot, 'ts': current.get('ts', 0)}


def _checkpoint_path(sess, session):
    return cloud_workspace_path(sess['server_url'], sess['user']['id']).with_suffix(f'.{session}-resume.json')


def _sync_checkpoints():
    from words.learn_resume import _validate_snapshot

    sess = read_cloud_session()
    conflict = False
    for session in ('learn', 'review'):
        path = _checkpoint_path(sess, session)
        endpoint = f'/api/desktop/{session}-resume/'
        with _WORKSPACE_LOCK:
            state = _read_json(path)
            pending = state.get('pending')
            known_revision = (state.get('remote') or {}).get('revision')
        checkpoint_conflict = False
        if pending:
            status, result = cloud_api_json('POST', endpoint, pending)
            checkpoint_conflict = status == 409
            conflict |= checkpoint_conflict
            if status != 409 and (status != 200 or not result.get('success')):
                return False, result.get('error') or '学习断点暂未同步'
            if status == 200:
                known_revision = pending['revision']
                with _WORKSPACE_LOCK:
                    latest = _read_json(path).get('pending')
                    if latest == pending:
                        latest = None
                    elif latest:
                        latest['previous'] = pending['revision']
                    _write_json(path, {'remote': pending, 'pending': latest})
        query = {'word_keys': '1'}
        if not checkpoint_conflict:
            query['known_revision'] = known_revision or ''
        query = urllib.parse.urlencode(query)
        status, remote = cloud_api_json('GET', f'{endpoint}?{query}')
        if status != 200:
            return False, remote.get('error') or '暂时无法读取云端学习断点'
        if remote.get('unchanged') is True:
            continue
        try:
            if remote.get('revision') is not None:
                UUID(remote['revision'])
            _validate_snapshot(remote.get('snapshot'), word_keys=True)
        except (ValueError, AttributeError, TypeError):
            return False, '云端学习断点格式无效'
        with _WORKSPACE_LOCK:
            latest = _read_json(path).get('pending')
            if latest == pending:
                latest = None
            _write_json(path, {'remote': remote, 'pending': latest})
    if conflict:
        return False, '背诵或复习已在其他设备更新，已保留云端断点'
    return True, ''


def pull_cloud_workspace(*, discard_local=False):
    global _SYNC_IN_PROGRESS
    with _SYNC_LOCK:
        sess = read_cloud_session()
        if not sess:
            return False, '尚未登录云端账号'
        _SYNC_IN_PROGRESS = True
        try:
            status, data = cloud_api_json('GET', '/api/desktop/sync/pull/?gzip=1', timeout=45)
            if status != 200 or not data.get('success'):
                err = data.get('error') or '无法下载网页版记录'
                _update_session_fields(last_error=err)
                return False, err
            rev = str(UUID(data['sync_revision']))
            from words.cloud_sync import apply_workspace_snapshot
            uid = (sess.get('user') or {}).get('id')
            with _WORKSPACE_LOCK:
                latest = read_cloud_session()
                if latest['dirty_count'] != sess['dirty_count'] or (latest['dirty'] and not discard_local):
                    return False, '本地仍有待同步改动，请再次同步'
                if latest['dirty']:
                    _backup_pending_workspace(sess)
                with cloud_workspace_context(sess):
                    apply_workspace_snapshot(
                        _learning_snapshot(data['snapshot']),
                        target_user_id=uid,
                        preserve_local_personal_keys=True,
                    )
                _update_session_fields(
                    synced_revision=rev,
                    server_revision=rev,
                    dirty=False,
                    dirty_count=0,
                    conflict=False,
                    last_sync_at=timezone.localtime().isoformat(),
                    last_error='',
                )
                _remember_cloud_profile(data, sess['token_enc'])
            return True, '已下载最新学习记录'
        except Exception:
            logger.exception('pull_cloud_workspace failed')
            message = '无法更新学习记录，已保留本机记录'
            _update_session_fields(last_error=message)
            return False, message
        finally:
            _SYNC_IN_PROGRESS = False


def _backup_pending_workspace(sess):
    workspace = cloud_workspace_path(sess['server_url'], sess['user']['id']).resolve()
    backups = Path(settings.BACKUP_DIR)
    backups.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=backups, prefix=f'{workspace.stem}-同步前-', suffix='.sqlite3',
                            delete=False) as pending:
        backup = Path(pending.name)
    try:
        with closing(sqlite3.connect(workspace.as_uri() + '?mode=ro', uri=True)) as source:
            with closing(sqlite3.connect(backup)) as target:
                source.backup(target)
                if target.execute('PRAGMA quick_check').fetchone() != ('ok',):
                    raise OSError('创建同步前备份失败')
    except (OSError, sqlite3.Error):
        backup.unlink(missing_ok=True)
        raise


def push_cloud_workspace():
    global _SYNC_IN_PROGRESS
    with _SYNC_LOCK:
        sess = read_cloud_session()
        if not sess:
            return False, '尚未登录云端账号'
        server_url, token = get_cloud_token()
        if not token:
            return False, '云端登录凭证已失效，请重新登录'
        _SYNC_IN_PROGRESS = True
        try:
            from words.cloud_sync import export_workspace_snapshot
            uid = (sess.get('user') or {}).get('id')
            with _WORKSPACE_LOCK, cloud_workspace_context(sess):
                snapshot = _learning_snapshot(export_workspace_snapshot(target_user_id=uid))
                snapshot_dirty_count = read_cloud_session()['dirty_count']
            payload = {
                'base_revision': sess.get('synced_revision', ''),
                'snapshot': snapshot,
            }
            status, _, raw = _http_request(
                'POST', server_url, '/api/desktop/sync/push/',
                token=token, json_body=payload, gzip_body=True, timeout=45,
            )
            data = json.loads(raw.decode('utf-8')) if raw else {}
            if status == 200 and isinstance(data, dict) and data.get('success'):
                rev = str(UUID(data['sync_revision']))
                with _WORKSPACE_LOCK:
                    pending = read_cloud_session()['dirty_count'] - snapshot_dirty_count
                    _update_session_fields(
                        synced_revision=rev,
                        server_revision=rev,
                        dirty=bool(pending),
                        dirty_count=pending,
                        conflict=False,
                        last_sync_at=timezone.localtime().isoformat(),
                        last_error='',
                    )
                return True, '已同步本机学习记录'
            err = (data.get('error') if isinstance(data, dict) else None) or '无法上传本机学习记录'
            _update_session_fields(last_error=err)
            return False, err
        except urllib.error.HTTPError as exc:
            data = _parse_json_error(exc)
            if exc.code == 409:
                _update_session_fields(
                    conflict=True,
                    server_revision=data.get('server_revision', ''),
                    last_error=data.get('error') or '云端与本地均有新改动，请确认后保留云端',
                )
                return False, data.get('error') or '同步冲突'
            err = data.get('error') or f'服务器错误 HTTP {exc.code}'
            _update_session_fields(last_error=err)
            return False, err
        except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException) as exc:
            reason = getattr(exc, 'reason', None) or str(exc)
            msg = f'当前离线或无法连接云端（{reason}），本地进度已保存，联网后可继续同步'
            _update_session_fields(last_error=msg)
            return False, msg
        except (ValueError, AttributeError, KeyError, TypeError, RecursionError):
            message = '服务器返回的同步结果无效，改动仍待上传'
            _update_session_fields(last_error=message)
            return False, message
        finally:
            _SYNC_IN_PROGRESS = False


def sync_now(strategy='auto'):
    with _sync_connection():
        return _sync_now(strategy)


def _learning_snapshot(snapshot):
    # Each platform keeps its own model configuration.
    result = {
        key: value for key, value in snapshot.items()
        if key not in ('personal_ai_models', 'shared_ai_models', 'ai_call_logs')
    }
    if isinstance(result.get('settings'), dict):
        result['settings'] = {
            key: value for key, value in result['settings'].items()
            if key not in ('model_refs', 'use_ai_meaning_check')
        }
    return result


def _sync_now(strategy):
    if strategy == 'pull':
        return _finish_sync(pull_cloud_workspace(discard_local=True))
    sess = read_cloud_session()
    if not sess:
        return False, '尚未登录云端账号'
    if sess.get('dirty'):
        if sess.get('conflict'):
            return False, '桌面版和网页版都有改动。请确认是否用网页版记录替换本机记录。'
        return _finish_sync(push_cloud_workspace())
    status, data = cloud_api_json('GET', '/api/desktop/me/?sync_only=1', timeout=10)
    if status != 200:
        message = data.get('error') or '无法连接云端'
        _update_session_fields(last_error=message)
        return False, message
    _remember_cloud_profile(data, sess['token_enc'])
    if data.get('sync_revision') and data.get('sync_revision') != sess.get('synced_revision'):
        return _finish_sync(pull_cloud_workspace())
    _update_session_fields(last_sync_at=timezone.localtime().isoformat(), last_error='', conflict=False)
    return _finish_sync((True, '当前已是最新同步状态'))


def _finish_sync(result):
    if not result[0]:
        return result
    ok, message = _sync_checkpoints()
    if not ok:
        _update_session_fields(last_error=message)
        return False, message
    return result


def login_to_cloud(server_url, username, password):
    with _sync_connection():
        return _login_to_cloud(server_url, username, password)


def _login_to_cloud(server_url, username, password):
    try:
        norm_url = normalize_server_url(server_url)
    except ValueError as exc:
        return False, str(exc)
    import socket as _socket
    device_name = _socket.gethostname() or 'Windows 桌面端'
    try:
        status, _, raw = _http_request(
            'POST', norm_url, '/api/desktop/login/',
            json_body={'username': username, 'password': password, 'device_name': device_name},
            timeout=15,
        )
        data = json.loads(raw.decode('utf-8')) if raw else {}
    except urllib.error.HTTPError as exc:
        err = _parse_json_error(exc)
        return False, err.get('error') or f'登录失败（HTTP {exc.code}）'
    except (urllib.error.URLError, OSError, TimeoutError, http.client.HTTPException) as exc:
        reason = getattr(exc, 'reason', None) or str(exc)
        return False, f'无法连接服务器 {norm_url}：{reason}'

    except ValueError:
        return False, '服务器没有返回有效的登录响应'
    if not isinstance(data, dict):
        return False, '服务器没有返回有效的登录响应'
    if status != 200 or not data.get('success') or not data.get('token'):
        return False, data.get('error') or '登录失败'
    user = data.get('user')
    if (not isinstance(data['token'], str) or not isinstance(user, dict)
            or type(user.get('id')) is not int or user['id'] <= 0):
        return False, '服务器没有返回有效的账号信息'

    try:
        token_encrypted = _protect_token(data['token'], norm_url, user['id'])
    except (OSError, ValueError, RuntimeError):
        return False, '无法安全保存登录凭证，请检查桌面数据目录'
    session_data = {
        'server_url': norm_url,
        'token_enc': token_encrypted,
        'user': data['user'],
        'site': data.get('site') or {'leaderboard_enabled': True},
        'synced_revision': '',
        'server_revision': data.get('sync_revision', ''),
        'dirty': False,
        'dirty_count': 0,
        'conflict': False,
        'last_sync_at': '',
        'last_error': '',
        'unread_message_count': 0,
        'announcements': [],
    }
    with _WORKSPACE_LOCK:
        previous = read_cloud_session()
        if previous and previous.get('dirty'):
            _save_pending_workspace(previous)
        path = cloud_workspace_path(norm_url, data['user']['id'])
        pending_path = path.with_suffix('.pending.json')
        if path.is_file():
            pending = _read_json(pending_path)
            if (isinstance(pending.get('synced_revision'), str) and pending.get('dirty') is True
                    and type(pending.get('dirty_count')) is int and pending['dirty_count'] > 0):
                session_data.update(
                    synced_revision=pending['synced_revision'], dirty=True, dirty_count=pending['dirty_count'],
                    conflict=pending.get('conflict') is True,
                )
        _write_cloud_session(session_data)
        pending_path.unlink(missing_ok=True)
    if session_data['dirty']:
        return True, '已登录，保留本机待同步的学习数据'
    ok, msg = pull_cloud_workspace()
    if not ok:
        with _WORKSPACE_LOCK:
            if previous:
                _write_cloud_session(previous)
            else:
                clear_cloud_session()
        return False, f'登录后未能下载学习记录。{msg}'
    _finish_sync((True, ''))
    return True, '登录成功，学习记录已同步'


def _save_pending_workspace(session):
    path = cloud_workspace_path(session['server_url'], session['user']['id'])
    _write_json(path.with_suffix('.pending.json'), {
        name: session.get(name) for name in ('synced_revision', 'dirty', 'dirty_count', 'conflict')
    })


def logout_from_cloud():
    with _SYNC_LOCK, _WORKSPACE_LOCK:
        session = read_cloud_session()
        if session and session.get('dirty'):
            _save_pending_workspace(session)
        clear_cloud_session()
    return True


def mark_local_dirty():
    with _SESSION_LOCK:
        sess = read_cloud_session()
        if not sess:
            return
        sess['dirty'] = True
        sess['dirty_count'] = int(sess.get('dirty_count', 0)) + 1
        _write_cloud_session(sess)
    _schedule_edit_sync()


def _schedule_edit_sync():
    global _next_edit_sync
    with _SYNC_WAKE:
        _next_edit_sync = monotonic() + EDIT_SYNC_DELAY_SECONDS
        _SYNC_WAKE.notify()


def _run_automatic_sync():
    global _next_edit_sync
    while True:
        close_old_connections()
        try:
            if read_cloud_session():
                sync_now('auto')
        except Exception:
            logger.debug('Scheduled cloud sync failed', exc_info=True)
        finally:
            close_old_connections()

        with _SYNC_WAKE:
            check_due = monotonic() + SYNC_INTERVAL_SECONDS
            while True:
                due = min(check_due, _next_edit_sync) if _next_edit_sync is not None else check_due
                remaining = due - monotonic()
                if remaining <= 0:
                    _next_edit_sync = None
                    break
                _SYNC_WAKE.wait(remaining)


def start_cloud_sync():
    global _sync_worker
    with _SYNC_WAKE:
        if _sync_worker is None or not _sync_worker.is_alive():
            _sync_worker = threading.Thread(target=_run_automatic_sync, daemon=True)
            _sync_worker.start()


class DesktopLearningRouter:
    def db_for_read(self, model, **hints):
        if model._meta.app_label == 'words':
            return learning_db()
        return DEFAULT_DB_ALIAS

    db_for_write = db_for_read

    def allow_migrate(self, db, app_label, **hints):
        if db == CLOUD_ALIAS and app_label not in {'words', 'auth', 'contenttypes'}:
            return False
        return None


class DesktopCloudMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if getattr(settings, 'SERVER_MODE', False):
            return self.get_response(request)
        if request.path_info.startswith('/api/desktop-cloud/'):
            return self.get_response(request)
        with _WORKSPACE_LOCK:
            response = self._workspace_response(request)
        if response.get('Content-Type', '').startswith('text/html'):
            response.headers.setdefault(
                'Content-Security-Policy',
                "connect-src 'self'; img-src 'self' data: blob:; media-src 'self' data: blob:;"
                " font-src 'self' data:; frame-src 'self' blob:; form-action 'self'",
            )
        return response

    def _workspace_response(self, request):
        sess = read_cloud_session()
        request.cloud_account = sess.get('user') if sess else None
        request.cloud_session = sess
        if not sess:
            return self.get_response(request)

        with cloud_workspace_context(sess):
            response = self.get_response(request)

        skip_dirty = (
            '/api/desktop-cloud/', '/api/privacy/', '/api/update/', '/api/user-messages/',
            '/api/token-grant/', '/api/learn-resume/', '/api/review-resume/', '/api/login-popups/',
        )
        if (request.method not in ('GET', 'HEAD', 'OPTIONS')
                and response.status_code < 400
                and not request.path_info.startswith(skip_dirty)):
            mark_local_dirty()
        return response
