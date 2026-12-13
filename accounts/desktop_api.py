"""Server-side endpoints for the Windows desktop client (EXE <-> Web sync & proxy)."""

import gzip
import hashlib
import io
import json
import secrets
import socket
import urllib.error
import urllib.request
from datetime import timedelta
from functools import wraps
from uuid import UUID

import jwt
from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.decorators import login_not_required
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from words.cloud_sync import apply_workspace_snapshot, export_workspace_snapshot
from words.learn_resume import _validate_snapshot, remap_checkpoint
from words.models import AIModel, Word
from words.secret_vault import VaultError

from .activity import DESKTOP_SESSION_LIFETIME, PRESENCE_WRITE_INTERVAL, ModelUnavailable, SharedQuotaExceeded
from .ai_gateway import open_ai_request, sync_shared_models, sync_user_grants
from .announcement_content import render_announcement
from .auth import (
    DESKTOP_AUDIENCE, bump_workspace_sync_revision, current_workspace_sync_revision,
    is_owner, jwt_key, site_state,
)
from .avatars import avatar_version
from .feedback import public_feedback
from .leaderboard import LEADERBOARD_LIMIT, _rankings
from .models import (
    Account, AccountAvatar, Announcement, DesktopSession, LearnResume, LoginEvent, ReviewResume,
    SharedModel, SupportMessage, TokenGrantApplication, UserTokenGrant, WorkspaceSyncState,
)
from .workspaces import user_workspace


def _pwd_tag(user):
    return hashlib.sha256((user.password or '').encode('utf-8')).hexdigest()[:16]


def _json_body(request, *, limit=64 * 1024):
    encoding = request.headers.get('Content-Encoding', '').lower()
    if encoding not in ('', 'identity', 'gzip'):
        raise ValueError('请求数据大小或编码无效')
    try:
        raw = request.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('请求数据超出大小限制')
        if encoding == 'gzip':
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as body:
                raw = body.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('解压后请求超出大小限制')
        data = json.loads(raw.decode('utf-8')) if raw else {}
    except (OSError, EOFError, RecursionError) as exc:
        raise ValueError('请求内容无效') from exc
    if not isinstance(data, dict):
        raise ValueError('JSON body must be an object')
    return data


def _serialize_account(account):
    user = account.user
    return {
        'id': account.pk,
        'username': user.username,
        'nickname': account.nickname,
        'email': account.email or '',
        'is_owner': is_owner(user),
        'avatar_version': str(avatar_version(account.pk) or ''),
        'privacy_agreed_version': account.privacy_agreed_version or '',
        'privacy_agreed_hash': account.privacy_agreed_hash or '',
        'welcome_step': account.welcome_step or '',
        'announcement_pending': bool(account.announcement_pending),
        'leaderboard_opt_in': bool(account.leaderboard_opt_in),
        'leaderboard_share_details': bool(account.leaderboard_share_details),
    }


def _serialize_site(site):
    return {
        'maintenance': bool(site and site.maintenance),
        'message': (site.message if site else '') or '',
        'leaderboard_enabled': bool(site.leaderboard_enabled if site else True),
        'privacy_version': getattr(settings, 'PRIVACY_VERSION', ''),
    }


def _unread_message_count(account):
    unread_feedback = SupportMessage.objects.filter(
        account=account, is_read=False,
    ).exclude(admin_reply='').exclude(admin_reply__isnull=True).count()
    unread_grant = TokenGrantApplication.objects.filter(
        account=account, is_read=False,
    ).exclude(status=TokenGrantApplication.Status.PENDING).count()
    return unread_feedback + unread_grant


def _serialize_announcements():
    items = []
    for item in Announcement.objects.filter(published=True)[:50]:
        items.append({
            'id': item.pk,
            'title': item.title,
            'body': item.body,
            'body_html': str(render_announcement(item.body)),
            'updated_at': timezone.localtime(item.updated_at).strftime('%Y-%m-%d %H:%M'),
            'stamp': str(int(item.updated_at.timestamp())),
        })
    return items


def _authenticate_desktop_request(request):
    auth = (request.META.get('HTTP_AUTHORIZATION') or '').strip()
    if not auth.startswith('Bearer '):
        return None, None, JsonResponse({'error': '请先登录云端账号'}, status=401)
    token = auth[7:].strip()
    try:
        claims = jwt.decode(
            token, jwt_key(), algorithms=['HS256'],
            audience=DESKTOP_AUDIENCE, issuer=DESKTOP_AUDIENCE,
            options={'require': ['exp', 'iat', 'sub', 'jti', 'iss', 'aud']},
        )
    except jwt.InvalidTokenError:
        return None, None, JsonResponse({'error': '云端登录凭证已过期或无效，请重新登录'}, status=401)

    jti = str(claims.get('jti') or '')
    now = timezone.now()
    session = (
        DesktopSession.objects.select_related('account__user')
        .filter(jti=jti, revoked_at__isnull=True, created_at__gt=now - DESKTOP_SESSION_LIFETIME)
        .first()
    )
    if session is None:
        return None, None, JsonResponse({'error': '云端登录已失效，请重新登录'}, status=401)
    account = session.account
    if not account or account.deleted_at is not None or str(account.pk) != str(claims.get('sub')):
        return None, None, JsonResponse({'error': '账号不存在或已注销'}, status=401)
    if not account.user.is_active:
        reason = (account.ban_reason or '').strip() or '违反系统使用规范或账号异常'
        return None, None, JsonResponse({'error': f'该账号已被封禁。封禁原因：{reason}'}, status=403)
    if claims.get('pwd') != _pwd_tag(account.user):
        return None, None, JsonResponse({'error': '账号密码已变更，请重新登录'}, status=401)

    site = site_state()
    if site and site.maintenance and not is_owner(account.user):
        return None, None, JsonResponse({'error': site.message or '网站维护中，请稍后再试'}, status=503)

    cutoff = now - PRESENCE_WRITE_INTERVAL
    if session.last_used_at <= cutoff:
        DesktopSession.objects.filter(
            pk=session.pk, revoked_at__isnull=True, last_used_at__lte=cutoff,
        ).update(last_used_at=now)
    return account, session, None


def desktop_api(methods, *, lock_writes=False):
    def decorator(view_func):
        @login_not_required
        @csrf_exempt
        @require_http_methods(methods)
        @wraps(view_func)
        def wrapped(request, *args, **kwargs):
            account, session, err = _authenticate_desktop_request(request)
            if err is not None:
                return err
            request.desktop_account = account
            request.desktop_session = session
            if lock_writes and request.method != 'GET':
                with transaction.atomic():
                    locked = Account.objects.select_for_update().filter(
                        pk=account.pk, deleted_at__isnull=True, user__is_active=True,
                        user__password=account.user.password, desktop_sessions__pk=session.pk,
                        desktop_sessions__revoked_at__isnull=True,
                    ).select_related('user').first()
                    if locked is None:
                        return JsonResponse({'error': '云端登录已失效，请重新登录'}, status=401)
                    request.desktop_account = locked
                    return view_func(request, *args, **kwargs)
            return view_func(request, *args, **kwargs)
        return wrapped
    return decorator


@login_not_required
@csrf_exempt
@require_http_methods(['POST'])
def desktop_login(request):
    try:
        data = _json_body(request)
    except (ValueError, OSError, EOFError):
        return JsonResponse({'error': '请求格式无效'}, status=400)

    if any(not isinstance(data.get(field, ''), str) for field in ('username', 'password', 'device_name')):
        return JsonResponse({'error': '请求格式无效'}, status=400)
    identifier = (data.get('username') or '').strip()[:150]
    password = data.get('password') or ''
    device_name = (data.get('device_name') or 'Windows 桌面端').strip()[:120]
    if not identifier or not isinstance(password, str) or not password:
        return JsonResponse({'error': '请输入用户名/邮箱和密码'}, status=400)

    accounts = Account.objects.select_related('user')
    if '@' in identifier:
        account_lookup = accounts.filter(email=identifier.lower(), deleted_at__isnull=True).first()
    else:
        account_lookup = accounts.filter(user__username=identifier, deleted_at__isnull=True).first()

    if account_lookup and not account_lookup.user.is_active:
        if account_lookup.user.check_password(password):
            reason = (account_lookup.ban_reason or '').strip() or '违反系统使用规范或账号异常'
            record_event_safe(account_lookup, account_lookup.user.username, LoginEvent.Result.BLOCKED)
            return JsonResponse({'error': f'该账号已被封禁。封禁原因：{reason}'}, status=403)
        record_event_safe(account_lookup, account_lookup.user.username, LoginEvent.Result.FAILED)
        return JsonResponse({'error': '用户名/邮箱或密码错误'}, status=401)

    user = authenticate(request, username=identifier, password=password)
    if user is None:
        res = LoginEvent.Result.BLOCKED if (account_lookup and account_lookup.deleted_at) else LoginEvent.Result.FAILED
        record_event_safe(account_lookup, account_lookup.user.username if account_lookup else '', res)
        return JsonResponse({'error': '用户名/邮箱或密码错误'}, status=401)

    site = site_state()
    if site and site.maintenance and not is_owner(user):
        acct = Account.objects.filter(user=user).first()
        record_event_safe(acct, user.username, LoginEvent.Result.BLOCKED)
        return JsonResponse({'error': site.message or '网站维护中，请稍后再登录'}, status=503)

    jti = secrets.token_urlsafe(32)
    with transaction.atomic():
        account, _ = Account.objects.get_or_create(user=user)
        changed = Account.objects.filter(
            pk=account.pk, deleted_at__isnull=True, user__is_active=True, user__password=user.password,
        ).update(announcement_pending=True)
        if not changed:
            return JsonResponse({'error': '该账号无法登录'}, status=403)
        session = DesktopSession.objects.create(account=account, jti=jti, device_name=device_name)
        get_user_model().objects.filter(pk=user.pk).update(last_login=session.created_at)
    now = timezone.now()
    token = jwt.encode(
        {
            'sub': str(account.pk),
            'user_id': str(user.pk),
            'jti': jti,
            'pwd': _pwd_tag(user),
            'iat': now,
            'exp': now + DESKTOP_SESSION_LIFETIME,
            'iss': DESKTOP_AUDIENCE,
            'aud': DESKTOP_AUDIENCE,
        },
        jwt_key(),
        algorithm='HS256',
    )
    account.announcement_pending = True
    record_event_safe(account, user.username, LoginEvent.Result.SUCCESS)

    return JsonResponse({
        'success': True,
        'token': token,
        'user': _serialize_account(account),
        'site': _serialize_site(site),
        'sync_revision': current_workspace_sync_revision(account),
    })


def record_event_safe(account, username, result):
    from .activity import record_event
    record_event(LoginEvent, account=account, username=username, result=result)


@desktop_api(['POST'])
def desktop_logout(request):
    DesktopSession.objects.filter(pk=request.desktop_session.pk, revoked_at__isnull=True).update(
        revoked_at=timezone.now(),
    )
    return JsonResponse({'success': True})


@desktop_api(['GET'])
def desktop_me(request):
    account = request.desktop_account
    if request.GET.get('sync_only') == '1':
        return JsonResponse({
            'success': True, 'sync_revision': current_workspace_sync_revision(account), 'nickname': account.nickname,
            'avatar_version': str(avatar_version(account.pk) or ''),
        })
    owner = is_owner(account.user)
    with user_workspace(account.user_id, owner):
        sync_shared_models()
        sync_user_grants()
        from words.models import AIModel
        shared_catalog = [
            {
                'shared_model_id': m.shared_model_id,
                'grant_id': m.grant_id,
                'provider': m.provider,
                'model_id': m.model_id,
                'display_name': m.display_name,
                'context': m.context,
                'vision': m.vision,
                'enabled': m.enabled,
            }
            for m in AIModel.objects.exclude(shared_model_id__isnull=True, grant_id__isnull=True).order_by('id')
        ]

    resume_row = LearnResume.objects.filter(account=account).first()
    return JsonResponse({
        'success': True,
        'user': _serialize_account(account),
        'site': _serialize_site(site_state()),
        'sync_revision': current_workspace_sync_revision(account),
        'unread_message_count': _unread_message_count(account),
        'announcements': _serialize_announcements(),
        'shared_ai_models': shared_catalog,
        'learn_resume': {
            'revision': str(resume_row.revision) if resume_row else None,
            'snapshot': resume_row.snapshot if resume_row else None,
            'ts': int(resume_row.updated_at.timestamp() * 1000) if resume_row else 0,
        },
    })


@desktop_api(['POST'])
@never_cache
def desktop_nickname(request):
    from .profile import NicknameForm

    try:
        data = _json_body(request, limit=4096)
        if not isinstance(data.get('nickname'), str):
            raise ValueError
    except (ValueError, UnicodeError):
        return JsonResponse({'error': '请输入有效的昵称'}, status=400)
    form = NicknameForm(data)
    if not form.is_valid():
        return JsonResponse({'error': form.errors['nickname'][0]}, status=400)
    nickname = form.cleaned_data['nickname']
    with transaction.atomic():
        changed = Account.objects.filter(
            pk=request.desktop_account.pk, deleted_at__isnull=True, user__is_active=True,
            user__password=request.desktop_account.user.password,
            desktop_sessions__pk=request.desktop_session.pk, desktop_sessions__revoked_at__isnull=True,
        ).update(nickname=nickname)
    if not changed:
        return JsonResponse({'error': '登录已失效，请重新登录'}, status=401)
    return JsonResponse({'success': True, 'nickname': nickname})


@desktop_api(['POST'])
def desktop_privacy_agree(request):
    try:
        body = _json_body(request)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        body = {}
    import re
    text_hash = str(body.get('text_hash') or '').strip().lower()
    if not re.fullmatch(r'[0-9a-f]{64}', text_hash):
        text_hash = ''
    account = request.desktop_account
    account.privacy_agreed_version = getattr(settings, 'PRIVACY_VERSION', '')
    account.privacy_agreed_hash = text_hash
    account.privacy_agreed_at = timezone.now()
    account.save(update_fields=['privacy_agreed_version', 'privacy_agreed_hash', 'privacy_agreed_at'])
    return JsonResponse({
        'success': True,
        'version': account.privacy_agreed_version,
        'text_hash': text_hash,
    })


@desktop_api(['POST'])
def desktop_next_login_popup(request):
    account = request.desktop_account
    with transaction.atomic():
        locked = Account.objects.select_for_update().get(pk=account.pk)
        popup = locked.welcome_step
        if popup:
            locked.welcome_step = (
                Account.WelcomeStep.GUIDE if popup == Account.WelcomeStep.AGREEMENT else Account.WelcomeStep.DONE
            )
            locked.save(update_fields=['welcome_step'])
        elif locked.announcement_pending:
            locked.announcement_pending = False
            locked.save(update_fields=['announcement_pending'])
            if Announcement.objects.filter(published=True).exists():
                popup = 'announcement'
    return JsonResponse({'popup': popup})


@desktop_api(['GET'])
def desktop_sync_pull(request):
    account = request.desktop_account
    owner = is_owner(account.user)
    with transaction.atomic():
        account = Account.objects.select_for_update().select_related('user').get(pk=account.pk)
        with user_workspace(account.user_id, owner):
            sync_shared_models()
            sync_user_grants()
            snapshot = export_workspace_snapshot(target_user_id=account.user_id)
            snapshot.pop('ai_call_logs', None)
        revision = current_workspace_sync_revision(account)

    resume_row = LearnResume.objects.filter(account=account).first()
    payload = {
        'success': True,
        'sync_revision': revision,
        'nickname': account.nickname,
        'avatar_version': str(avatar_version(account.pk) or ''),
        'snapshot': snapshot,
        'learn_resume': {
            'revision': str(resume_row.revision) if resume_row else None,
            'snapshot': resume_row.snapshot if resume_row else None,
            'ts': int(resume_row.updated_at.timestamp() * 1000) if resume_row else 0,
        },
    }
    raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    if request.GET.get('gzip') == '1' or 'gzip' in (request.META.get('HTTP_ACCEPT_ENCODING') or '').lower():
        resp = HttpResponse(gzip.compress(raw, compresslevel=6), content_type='application/json; charset=utf-8')
        resp['Content-Encoding'] = 'gzip'
        return resp
    return HttpResponse(raw, content_type='application/json; charset=utf-8')


@desktop_api(['POST'])
def desktop_sync_push(request):
    account = request.desktop_account
    try:
        body = _json_body(request, limit=settings.DATA_UPLOAD_MAX_MEMORY_SIZE)
    except (ValueError, OSError, EOFError):
        return JsonResponse({'error': '同步数据包格式无效'}, status=400)

    snapshot = body.get('snapshot')
    if not isinstance(snapshot, dict):
        return JsonResponse({'error': '缺少同步数据快照'}, status=400)
    snapshot.pop('ai_call_logs', None)
    try:
        base_revision = str(UUID(body['base_revision']))
    except (ValueError, AttributeError, TypeError, KeyError):
        return JsonResponse({'error': '同步版本无效，请先从云端拉取'}, status=400)

    with transaction.atomic():
        Account.objects.select_for_update().get(pk=account.pk)
        current_rev = current_workspace_sync_revision(account)
        if base_revision != current_rev:
            return JsonResponse({
                'error': '云端数据已在其他终端更新，请在桌面端确认后保留云端',
                'conflict': True,
                'server_revision': current_rev,
            }, status=409)

        owner = is_owner(account.user)
        with user_workspace(account.user_id, owner):
            try:
                apply_workspace_snapshot(
                    snapshot,
                    target_user_id=account.user_id,
                    preserve_local_personal_keys=True,
                    sync_shared_catalog=False,
                    desktop_upload=True,
                )
            except (TypeError, ValueError, KeyError, AttributeError, ValidationError, DatabaseError):
                return JsonResponse({'error': '同步数据内容无效，原有学习数据已保留'}, status=400)
            sync_shared_models()
            sync_user_grants()

        new_rev = bump_workspace_sync_revision(account)

    return JsonResponse({
        'success': True,
        'sync_revision': new_rev,
    })


@desktop_api(['GET', 'POST'])
def desktop_learn_resume(request, session='learn'):
    account = request.desktop_account
    model = ReviewResume if session == 'review' else LearnResume
    if request.method == 'GET':
        row = model.objects.filter(account=account).first()
        revision = str(row.revision) if row else None
        if request.GET.get('known_revision') == (revision or ''):
            return JsonResponse({'success': True, 'unchanged': True})
        snapshot = row.snapshot if row else None
        if snapshot and request.GET.get('word_keys') == '1':
            with user_workspace(account.user_id, is_owner(account.user)):
                ids = {word_id for word_id, _ in snapshot['queue']}
                names = dict(Word.objects.filter(pk__in=ids).values_list('pk', 'word'))
            snapshot = remap_checkpoint(snapshot, names) if ids <= names.keys() else None
        return JsonResponse({
            'success': True,
            'revision': revision,
            'snapshot': snapshot,
            'ts': int(row.updated_at.timestamp() * 1000) if row else 0,
        })

    try:
        data = _json_body(request, limit=2_000_000)
        previous = UUID(data['previous']) if data.get('previous') is not None else None
        revision = UUID(data['revision'])
        snapshot = data.get('snapshot')
        word_keys = data.get('word_keys') is True
        _validate_snapshot(snapshot, word_keys=word_keys)
        if snapshot and word_keys:
            names = {name for name, _ in snapshot['queue']}
            with user_workspace(account.user_id, is_owner(account.user)):
                ids = dict(Word.objects.filter(word__in=names).values_list('word', 'pk'))
            if names - ids.keys():
                return JsonResponse({'error': '请先同步续学队列中的自建词汇'}, status=422)
            snapshot = remap_checkpoint(snapshot, ids)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OSError, EOFError):
        return JsonResponse({'error': '背诵进度格式有误'}, status=400)

    with transaction.atomic():
        Account.objects.select_for_update().get(pk=account.pk)
        row = model.objects.select_for_update().filter(account=account).first()
        current = row.revision if row else None
        if revision == current:
            return JsonResponse({'success': True})
        if previous != current:
            return JsonResponse({'error': '背诵进度已在另一页面更新'}, status=409)
        if row is None:
            row = model(account=account)
        row.revision = revision
        row.snapshot = snapshot
        row.save()
    return JsonResponse({'success': True})


_AI_TICKET_SALT = 'desktop-ai-access-v1'
_AI_TICKET_AGE = 300
_AI_RESPONSE_LIMIT = 5 * 1024 * 1024


def _ai_ticket_claims(request):
    return {'account': request.desktop_account.pk, 'session': request.desktop_session.jti}


def _personal_ai_models():
    return AIModel.objects.filter(
        enabled=True, shared_model_id=None, grant_id=None, desktop_remote_ref=None,
    ).filter(~Q(api_key_encrypted='') | ~Q(api_key=''))


@desktop_api(['GET'])
@never_cache
def desktop_ai_access(request):
    from .ai_gateway import grant_key_source, https_endpoint
    from words.views import resolve_ai_endpoint

    account = request.desktop_account
    access = {
        'ticket': signing.dumps(_ai_ticket_claims(request), salt=_AI_TICKET_SALT),
        'expires_in': _AI_TICKET_AGE,
    }
    if request.GET.get('ticket_only') == '1':
        return JsonResponse(access)
    catalog = []

    def add(kind, model, name, endpoint, vision):
        try:
            https_endpoint(endpoint)
        except ValueError:
            return
        catalog.append({
            'ref': f'{kind}:{model.pk}', 'name': name[:100],
            'model_id': model.model_id, 'vision': vision,
        })

    with user_workspace(account.user_id, is_owner(account.user)):
        for model in _personal_ai_models().defer('api_key', 'api_key_encrypted'):
            add('personal', model, f'网页 · {model.display_name or model.model_id}',
                resolve_ai_endpoint(model.base_url, model.endpoint), model.vision)
    for model in SharedModel.objects.filter(enabled=True).exclude(encrypted_key='').defer('encrypted_key'):
        add('shared', model, f'网页公共 · {model.name}', model.endpoint, model.vision)
    for grant in account.token_grants.filter(enabled=True).select_related('incentive_model', 'shared_model'):
        source = grant_key_source(grant)
        if source and source.encrypted_key:
            model = grant.incentive_model or grant.shared_model
            add('grant', grant, f'网页激励 · {grant.name}', grant.endpoint, model.vision if model else True)

    return JsonResponse({**access, 'models': catalog})


def _desktop_ai_messages(messages):
    if not isinstance(messages, list) or not messages or len(messages) > 200:
        raise ValueError
    cleaned = []
    for message in messages:
        if not isinstance(message, dict) or message.get('role') not in ('user', 'assistant', 'system'):
            raise ValueError
        content = message.get('content')
        if isinstance(content, list):
            parts = []
            for part in content:
                if not isinstance(part, dict):
                    raise ValueError
                if part.get('type') == 'text' and isinstance(part.get('text'), str):
                    parts.append({'type': 'text', 'text': part['text']})
                    continue
                image = part.get('image_url')
                url = image.get('url') if isinstance(image, dict) else None
                if (part.get('type') != 'image_url' or not isinstance(url, str)
                        or not url.startswith(('data:image/png;base64,', 'data:image/jpeg;base64,',
                                               'data:image/webp;base64,', 'data:image/gif;base64,'))):
                    raise ValueError
                parts.append({'type': 'image_url', 'image_url': {'url': url}})
            content = parts
        elif not isinstance(content, str):
            raise ValueError
        cleaned.append({'role': message['role'], 'content': content})
    return cleaned


def _desktop_ai_result(raw, authorization):
    if len(raw) > _AI_RESPONSE_LIMIT:
        raise ValueError
    result = json.loads(raw)
    choices = result.get('choices') if isinstance(result, dict) else None
    first = choices[0] if isinstance(choices, list) and choices else None
    message = first.get('message') if isinstance(first, dict) else None
    if not isinstance(message, dict):
        raise ValueError
    key = authorization.removeprefix('Bearer ').strip()
    filtered = {}
    for field in ('content', 'reasoning_content'):
        value = message.get(field)
        if isinstance(value, str):
            filtered[field] = value.replace(key, '[已隐藏]') if key else value
        elif field == 'content' and value is None:
            filtered[field] = None
        elif field == 'content':
            raise ValueError
    return {'choices': [{'message': filtered}]}


@desktop_api(['POST'])
@never_cache
def desktop_ai_proxy(request):
    from words.views import _model_plain_key, build_ai_headers, resolve_ai_endpoint

    ticket = request.headers.get('X-Desktop-AI-Ticket', '')
    try:
        claims = signing.loads(ticket, salt=_AI_TICKET_SALT, max_age=_AI_TICKET_AGE)
        if claims != _ai_ticket_claims(request):
            raise signing.BadSignature
    except (signing.BadSignature, ValueError):
        return JsonResponse({'error': '网页模型授权已失效，请刷新模型后重试'}, status=403)

    try:
        body = _json_body(request, limit=settings.DATA_UPLOAD_MAX_MEMORY_SIZE)
        kind, separator, raw_id = body.get('ref', '').partition(':')
        if (not separator or kind not in ('personal', 'shared', 'grant')
                or len(raw_id) > 19 or not raw_id.isascii() or not raw_id.isdecimal()
                or not 0 < int(raw_id) <= 2**63 - 1):
            raise ValueError
        model_pk = int(raw_id)
        payload = body['payload']
        if not isinstance(payload, dict):
            raise ValueError
        params = {'messages': _desktop_ai_messages(payload.get('messages'))}
        if type(payload.get('temperature')) in (int, float) and 0 <= payload['temperature'] <= 2:
            params['temperature'] = payload['temperature']
        if type(payload.get('max_tokens')) is int and payload['max_tokens'] > 0:
            params['max_tokens'] = min(payload['max_tokens'], 8192)
        timeout = body.get('timeout')
        timeout = max(5, min(300, timeout)) if type(timeout) is int else 180
    except (ValueError, TypeError, KeyError, AttributeError):
        return JsonResponse({'error': '网页模型请求格式无效'}, status=400)

    account = request.desktop_account
    try:
        with user_workspace(account.user_id, is_owner(account.user)):
            key = ''
            cfg = {}
            if kind == 'shared':
                model = SharedModel.objects.filter(pk=model_pk, enabled=True).defer('encrypted_key').first()
                if model:
                    cfg['shared_model_id'] = model.pk
            elif kind == 'grant':
                model = account.token_grants.filter(pk=model_pk, enabled=True).defer('encrypted_key').first()
                if model:
                    cfg['grant_id'] = model.pk
            else:
                model = _personal_ai_models().filter(pk=model_pk).first()
                if model:
                    key = _model_plain_key(model)
                    if not key:
                        model = None
            if model is None:
                return JsonResponse({'error': '网页模型不可用，请刷新列表后重试'}, status=404)
            endpoint = resolve_ai_endpoint(model.base_url if kind == 'personal' else '', model.endpoint)
            params['model'] = cfg['model_id'] = model.model_id
            upstream_request = urllib.request.Request(
                endpoint, data=json.dumps(params, ensure_ascii=False).encode('utf-8'),
                headers=build_ai_headers(key), method='POST',
            )
            with open_ai_request(upstream_request, timeout, cfg) as upstream:
                result = _desktop_ai_result(
                    upstream.read(_AI_RESPONSE_LIMIT + 1),
                    upstream_request.get_header('Authorization', ''),
                )
        return JsonResponse(result)
    except SharedQuotaExceeded as exc:
        exc.close()
        return JsonResponse({'error': '该网页模型的今日额度已用完'}, status=429)
    except ModelUnavailable:
        return JsonResponse({'error': '该网页模型当前不可用'}, status=400)
    except urllib.error.HTTPError as exc:
        exc.close()
        return JsonResponse({'error': '模型服务拒绝了请求，请在网页端检查模型配置'}, status=502)
    except (socket.timeout, TimeoutError):
        return JsonResponse({'error': 'AI 请求超时'}, status=504)
    except (OSError, ValueError, RecursionError, VaultError):
        return JsonResponse({'error': '模型服务暂时不可用或响应异常'}, status=502)


@desktop_api(['GET', 'POST', 'DELETE'], lock_writes=True)
def desktop_token_grant(request):
    account = request.desktop_account
    if request.method == 'GET':
        app = account.grant_applications.order_by('-created_at').first()
        active_grants = account.token_grants.filter(enabled=True)
        return JsonResponse({
            'success': True,
            'has_grant': active_grants.exists(),
            'grant_count': active_grants.count(),
            'application': {
                'id': app.pk,
                'status': app.status,
                'status_display': app.get_status_display(),
                'reason': app.reason,
                'created_at': app.created_at.strftime('%Y-%m-%d %H:%M'),
            } if app else None,
        })

    if request.method == 'DELETE':
        deleted, _ = account.grant_applications.filter(status=TokenGrantApplication.Status.PENDING).delete()
        return JsonResponse({
            'success': True,
            'message': '已撤回专属 Token 激励申请。' if deleted else '暂无可撤回的申请。',
        })

    try:
        data = _json_body(request)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'error': '请求格式错误'}, status=400)

    if data.get('action') == 'cancel':
        grant_id = data.get('grant_id')
        if grant_id is not None and (type(grant_id) is not int or not 0 < grant_id <= 2**63 - 1):
            return JsonResponse({'error': '无效的激励额度标识'}, status=400)
        if grant_id:
            grant = account.token_grants.filter(pk=grant_id).first()
            if grant:
                grant.delete()
        else:
            account.token_grants.all().delete()
        with user_workspace(account.user_id, is_owner(account.user)):
            sync_user_grants()
        return JsonResponse({'success': True, 'message': '已成功取消专属 Token。'})

    if not isinstance(data.get('reason', ''), str):
        return JsonResponse({'error': '申请说明格式错误'}, status=400)
    reason = data.get('reason', '').strip()[:1000]
    if account.token_grants.filter(enabled=True).exists():
        return JsonResponse({'error': '您已拥有正在生效的专属激励 Token，无需重复申请。'}, status=400)
    app = account.grant_applications.filter(status=TokenGrantApplication.Status.PENDING).first()
    if app:
        app.reason = reason
        app.save(update_fields=['reason'])
    else:
        app = TokenGrantApplication.objects.create(
            account=account, reason=reason, status=TokenGrantApplication.Status.PENDING,
        )
    return JsonResponse({
        'success': True,
        'message': '专属 Token 激励申请已提交，请等待管理员核对审核。',
        'application': {
            'id': app.pk,
            'status': app.status,
            'status_display': app.get_status_display(),
            'reason': app.reason,
            'created_at': app.created_at.strftime('%Y-%m-%d %H:%M'),
        },
    })


def _mask_username(username):
    if not username:
        return '匿名学习者'
    if len(username) <= 2:
        return username[0] + '*'
    return username[:2] + '***' + username[-1]


@desktop_api(['GET'])
def desktop_messages(request):
    account = request.desktop_account
    my_messages = []
    for fb in SupportMessage.objects.filter(account=account).order_by('-created_at')[:30]:
        my_messages.append({
            'id': fb.pk,
            'type': 'feedback',
            'title': f'留言回复 · {fb.get_category_display()}',
            'category': fb.category,
            'category_display': fb.get_category_display(),
            'body': fb.body,
            'contact': fb.contact,
            'is_public': fb.is_public,
            'admin_reply': fb.admin_reply or '',
            'has_reply': bool(fb.admin_reply),
            'replied_at': fb.replied_at.strftime('%Y-%m-%d %H:%M') if fb.replied_at else '',
            'resolved': fb.resolved_at is not None,
            'is_read': fb.is_read,
            'created_at': fb.created_at.strftime('%Y-%m-%d %H:%M'),
            'sort_time': fb.replied_at or fb.created_at,
        })
    for app in TokenGrantApplication.objects.filter(account=account).order_by('-created_at')[:20]:
        my_messages.append({
            'id': app.pk,
            'type': 'token_grant',
            'title': f'专属 Token 激励申请 · {app.get_status_display()}',
            'category': 'token_grant',
            'category_display': '专属Token激励计划',
            'status': app.status,
            'status_display': app.get_status_display(),
            'body': app.reason or '（未填写申请说明）',
            'admin_reply': app.admin_reply or '',
            'has_reply': bool(app.admin_reply),
            'replied_at': app.reviewed_at.strftime('%Y-%m-%d %H:%M') if app.reviewed_at else '',
            'resolved': app.status != TokenGrantApplication.Status.PENDING,
            'is_read': app.is_read,
            'created_at': app.created_at.strftime('%Y-%m-%d %H:%M'),
            'sort_time': app.reviewed_at or app.created_at,
        })
    my_messages.sort(key=lambda m: m['sort_time'], reverse=True)
    for m in my_messages:
        m.pop('sort_time', None)

    category_filter = (request.GET.get('category') or '').strip()
    public_qs = public_feedback()
    if category_filter and category_filter in SupportMessage.Category.values:
        public_qs = public_qs.filter(category=category_filter)
    public_messages = []
    for item in public_qs.order_by('-pk')[:60]:
        author = item.account.user.username if (item.account and item.account.user) else ''
        public_messages.append({
            'id': item.pk,
            'author': _mask_username(author),
            'category': item.category,
            'category_display': item.get_category_display(),
            'body': item.body,
            'admin_reply': item.admin_reply or '',
            'has_reply': bool(item.admin_reply),
            'replied_at': item.replied_at.strftime('%Y-%m-%d %H:%M') if item.replied_at else '',
            'created_at': item.created_at.strftime('%Y-%m-%d %H:%M'),
        })

    return JsonResponse({
        'success': True,
        'unread_count': _unread_message_count(account),
        'my_messages': my_messages,
        'public_messages': public_messages,
        'categories': [{'value': c.value, 'label': c.label} for c in SupportMessage.Category],
    })


@desktop_api(['POST'])
def desktop_messages_read(request):
    account = request.desktop_account
    try:
        data = _json_body(request)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'error': '消息格式无效'}, status=400)
    msg_type = data.get('type', 'all')
    msg_id = data.get('id')
    if msg_type not in ('all', 'feedback', 'token_grant') or (
        msg_type != 'all' and (type(msg_id) is not int or not 0 < msg_id <= 2**63 - 1)
    ):
        return JsonResponse({'error': '无效的消息标识'}, status=400)
    if msg_type == 'feedback' and msg_id:
        SupportMessage.objects.filter(account=account, pk=msg_id).update(is_read=True)
    elif msg_type == 'token_grant' and msg_id:
        TokenGrantApplication.objects.filter(account=account, pk=msg_id).update(is_read=True)
    else:
        SupportMessage.objects.filter(account=account, is_read=False).update(is_read=True)
        TokenGrantApplication.objects.filter(account=account, is_read=False).update(is_read=True)
    return JsonResponse({'success': True, 'unread_count': _unread_message_count(account)})


@desktop_api(['POST'], lock_writes=True)
def desktop_messages_post(request):
    account = request.desktop_account
    try:
        data = _json_body(request)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'error': '留言格式无效。'}, status=400)

    if any(not isinstance(data.get(field, ''), str) for field in ('body', 'contact', 'category')):
        return JsonResponse({'error': '留言格式无效。'}, status=400)
    body = data.get('body', '').strip()[:3000]
    if not body:
        return JsonResponse({'error': '请填写留言或反馈内容。'}, status=400)
    category = data.get('category', SupportMessage.Category.QUESTION)
    if category not in SupportMessage.Category.values:
        category = SupportMessage.Category.QUESTION
    contact = (data.get('contact') or '').strip()[:200]
    is_public = data.get('is_public') is True and category != SupportMessage.Category.EMAIL_ACCESS

    cutoff = timezone.now() - timedelta(seconds=30)
    if SupportMessage.objects.filter(account=account, created_at__gte=cutoff, body=body).exists():
        return JsonResponse({'error': '提交过于频繁，请稍后再试。'}, status=429)
    msg = SupportMessage.objects.create(
        account=account, category=category, body=body, contact=contact, is_public=is_public,
    )
    return JsonResponse({
        'success': True,
        'message': '留言已提交！管理员回复后将在「我的消息」中提醒您。',
        'id': msg.pk,
    })


@desktop_api(['GET', 'POST'])
def desktop_leaderboard(request):
    account = request.desktop_account
    site = site_state()
    enabled = bool(site and site.leaderboard_enabled)

    if request.method == 'POST':
        try:
            data = _json_body(request)
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return JsonResponse({'error': '请求格式错误'}, status=400)
        action = data.get('action')
        if action not in ('join', 'leave', 'share_details', 'hide_details'):
            return JsonResponse({'error': '无效的排行榜操作。'}, status=400)
        with transaction.atomic():
            locked = Account.objects.select_for_update().get(pk=account.pk)
            if action in {'join', 'share_details'} and not (site_state() and site_state().leaderboard_enabled):
                return JsonResponse({'error': '排行榜目前已关闭。'}, status=400)
            if action in {'join', 'leave'}:
                locked.leaderboard_opt_in = action == 'join'
            locked.leaderboard_share_details = (
                locked.leaderboard_opt_in and action in {'join', 'share_details'}
            )
            locked.save(update_fields=['leaderboard_opt_in', 'leaderboard_share_details'])
            account = locked
        return JsonResponse({
            'success': True,
            'joined': account.leaderboard_opt_in,
            'shares_details': account.leaderboard_share_details,
        })

    period = 'today' if request.GET.get('period') == 'today' else 'week'
    today = timezone.localdate()
    first_day = today if period == 'today' else today - timedelta(days=today.weekday())
    payload = {
        'success': True,
        'enabled': enabled,
        'joined': account.leaderboard_opt_in,
        'shares_details': account.leaderboard_share_details,
        'period': period,
        'first_day': first_day.isoformat(),
        'today': today.isoformat(),
        'limit': LEADERBOARD_LIMIT,
        'rows': [],
        'own_row': None,
        'ranked_count': 0,
        'ranking_error': False,
    }
    if enabled:
        try:
            rows, own_row, ranked_count = _rankings(today, first_day, account.pk)
            for row in rows:
                row['avatar_version'] = str(row['avatar_version']) if row.get('avatar_version') else ''
            if own_row:
                own_row['avatar_version'] = str(own_row['avatar_version']) if own_row.get('avatar_version') else ''
            payload['rows'] = rows
            payload['own_row'] = own_row
            payload['ranked_count'] = ranked_count
        except DatabaseError:
            payload['ranking_error'] = True
    return JsonResponse(payload)


@desktop_api(['GET'])
def desktop_avatar(request, pk, version):
    avatars = AccountAvatar.objects.filter(
        account_id=pk, version=version, account__deleted_at__isnull=True, account__user__is_active=True,
    )
    if pk != request.desktop_account.pk:
        if not getattr(site_state(), 'leaderboard_enabled', False):
            raise Http404
        avatars = avatars.filter(account__leaderboard_opt_in=True)
    avatar = get_object_or_404(avatars)
    response = HttpResponse(bytes(avatar.image), content_type='image/webp')
    response['Cache-Control'] = 'private, no-store'
    return response
