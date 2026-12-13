import secrets
import uuid
from contextlib import nullcontext
from datetime import timedelta

import jwt
from django.conf import settings
from django.contrib.auth import authenticate, logout
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.views import LoginView, LogoutView
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.cache import add_never_cache_headers, patch_vary_headers
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.http import require_POST

from .activity import PRESENCE_WRITE_INTERVAL, record_event
from .models import Account, Announcement, DesktopSession, LoginEvent, SiteState, WorkspaceSyncState
from .workspaces import user_workspace


COOKIE = 'lexizx_access'
AUDIENCE = 'lexizx-web'
DESKTOP_AUDIENCE = 'lexizx-desktop'
PRESENCE_PATH = '/api/presence/'


def revoke_desktop_sessions(account):
    """Revoke all active desktop tokens for an account (e.g. password reset, ban, deletion)."""
    if account is not None:
        DesktopSession.objects.filter(account=account, revoked_at__isnull=True).update(revoked_at=timezone.now())


def bump_workspace_sync_revision(account):
    """Advance the server workspace sync revision so desktop clients know cloud state changed."""
    if account is None:
        return None
    rev = uuid.uuid4()
    WorkspaceSyncState.objects.update_or_create(account=account, defaults={'revision': rev})
    return str(rev)


def current_workspace_sync_revision(account):
    if account is None:
        return ''
    state, _ = WorkspaceSyncState.objects.get_or_create(account=account, defaults={'revision': uuid.uuid4()})
    return str(state.revision)


def is_owner(user):
    return user.is_authenticated and user.is_superuser and user.username == settings.OWNER_USERNAME


def site_state():
    return SiteState.objects.filter(pk=1).first()


def jwt_key():
    return salted_hmac('lexizx.jwt.v1', AUDIENCE, algorithm='sha256').digest()


def valid_login(request, account):
    if not account or not account.login_id or account.deleted_at:
        return False
    try:
        claims = jwt.decode(
            request.COOKIES.get(COOKIE, ''), jwt_key(), algorithms=['HS256'],
            audience=AUDIENCE, issuer=AUDIENCE,
            options={'require': ['exp', 'iat', 'sub', 'jti', 'iss', 'aud']},
        )
    except jwt.InvalidTokenError:
        return False
    sub_matches = claims.get('sub') in (str(account.pk), str(account.user_id))
    return sub_matches and constant_time_compare(claims.get('jti', ''), account.login_id)


class EmailBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, **kwargs):
        if username and '@' in username:
            username = Account.objects.filter(email=username.strip().lower(), deleted_at__isnull=True).values_list(
                'user__username', flat=True,
            ).first() or ''
        return super().authenticate(request, username=username, password=password, **kwargs)


class PortalAuthenticationForm(AuthenticationForm):
    def clean(self):
        username = self.cleaned_data.get('username')
        password = self.cleaned_data.get('password')

        if username is not None and password:
            identifier = username.strip()
            if '@' in identifier:
                account = Account.objects.select_related('user').filter(
                    email=identifier.lower(), deleted_at__isnull=True
                ).first()
            else:
                account = Account.objects.select_related('user').filter(
                    user__username=identifier, deleted_at__isnull=True
                ).first()

            if account and not account.user.is_active:
                if account.user.check_password(password):
                    self.confirm_login_allowed(account.user)
                raise self.get_invalid_login_error()

            self.user_cache = authenticate(
                self.request, username=username, password=password
            )
            if self.user_cache is None:
                raise self.get_invalid_login_error()
            else:
                self.confirm_login_allowed(self.user_cache)

        return self.cleaned_data

    def confirm_login_allowed(self, user):
        if not user.is_active:
            account = getattr(user, 'account', None) or Account.objects.filter(user=user).first()
            reason = (account.ban_reason if account and account.ban_reason else '').strip() or '违反系统使用规范或账号异常'
            raise ValidationError(
                f'该账号已被封禁。封禁原因：{reason}',
                code='banned',
            )


class PortalLogin(LoginView):
    form_class = PortalAuthenticationForm
    template_name = 'owner_login.html'

    def get_context_data(self, **kwargs):
        from .registration import registration_ready

        site = self.request.site_state
        return super().get_context_data(
            signup_available=registration_ready() and (site is None or site.registration_open),
            site_state=site, **kwargs,
        )

    def form_invalid(self, form):
        identifier = form.data.get('username', '').strip()[:150]
        accounts = Account.objects.select_related('user')
        if '@' in identifier:
            account = accounts.filter(email=identifier.lower(), deleted_at__isnull=True).first()
        else:
            account = accounts.filter(user__username=identifier).first()
        result = LoginEvent.Result.FAILED
        if account and (not account.user.is_active or account.deleted_at):
            result = LoginEvent.Result.BLOCKED
        record_event(LoginEvent, account=account, username=account.user.username if account else '', result=result)
        return super().form_invalid(form)

    def form_valid(self, form):
        user = form.get_user()
        if self.request.site_state and self.request.site_state.maintenance and not is_owner(user):
            account = Account.objects.filter(user=user).first()
            record_event(LoginEvent, account=account, username=user.username, result=LoginEvent.Result.BLOCKED)
            form.add_error(None, '网站维护中，请稍后再登录。')
            return self.render_to_response(self.get_context_data(form=form), status=503)
        account, _ = Account.objects.get_or_create(user=user)
        login_id = secrets.token_urlsafe(32)
        now = timezone.now()
        updated = Account.objects.filter(
            pk=account.pk, deleted_at__isnull=True, user__is_active=True, user__password=user.password,
        ).update(login_id=login_id, announcement_pending=True, web_last_seen_at=now)
        if not updated:
            form.add_error(None, '该账号无法登录。')
            return self.form_invalid(form)
        valid_for = getattr(settings, 'SESSION_COOKIE_AGE', 60 * 60 * 24 * 90)
        token = jwt.encode(
            {'sub': str(account.pk), 'user_id': str(user.pk), 'jti': login_id, 'iat': now,
             'exp': now + timedelta(seconds=valid_for),
             'iss': AUDIENCE, 'aud': AUDIENCE},
            jwt_key(), algorithm='HS256',
        )
        if hasattr(self.request, 'session'):
            self.request.session.set_expiry(valid_for)
        response = super().form_valid(form)
        is_secure = settings.SESSION_COOKIE_SECURE and (self.request.is_secure() or not getattr(settings, 'DEBUG', False))
        samesite = getattr(settings, 'SESSION_COOKIE_SAMESITE', 'Lax')
        response.set_cookie(COOKIE, token, max_age=valid_for, secure=is_secure,
                            httponly=True, samesite=samesite)
        record_event(LoginEvent, account=account, username=user.username, result=LoginEvent.Result.SUCCESS)
        return response


class PortalLogout(LogoutView):
    def post(self, request, *args, **kwargs):
        if request.login_account:
            Account.objects.filter(pk=request.login_account.pk, login_id=request.login_account.login_id).update(login_id='')
        response = super().post(request, *args, **kwargs)
        samesite = getattr(settings, 'SESSION_COOKIE_SAMESITE', 'Lax')
        response.delete_cookie(COOKIE, samesite=samesite)
        return response


@login_required
@require_POST
def refresh_presence(request):
    account = request.login_account
    now = timezone.now()
    cutoff = now - PRESENCE_WRITE_INTERVAL
    if not account.web_last_seen_at or account.web_last_seen_at <= cutoff:
        Account.objects.filter(
            pk=account.pk, login_id=account.login_id, deleted_at__isnull=True,
            user__is_active=True, user__password=request.user.password,
        ).filter(Q(web_last_seen_at__lte=cutoff) | Q(web_last_seen_at__isnull=True)).update(web_last_seen_at=now)
    request.skip_session_refresh = True
    return HttpResponse(status=204)


def lock_current_account(request):
    account = Account.objects.select_for_update().select_related('user').filter(
        pk=request.user.pk, login_id=request.login_account.login_id, deleted_at__isnull=True,
        user__is_active=True, user__password=request.user.password,
    ).first()
    if account is None:
        raise PermissionDenied
    return account


@login_required
@require_POST
def next_login_popup(request):
    with transaction.atomic():
        account = lock_current_account(request)
        popup = account.welcome_step
        if popup:
            account.welcome_step = (
                Account.WelcomeStep.GUIDE if popup == Account.WelcomeStep.AGREEMENT else Account.WelcomeStep.DONE
            )
            account.save(update_fields=['welcome_step'])
        elif account.announcement_pending:
            account.announcement_pending = False
            account.save(update_fields=['announcement_pending'])
            if Announcement.objects.filter(published=True).exists():
                popup = 'announcement'
    return JsonResponse({'popup': popup})


class PortalSessionMiddleware(SessionMiddleware):
    def process_response(self, request, response):
        # Thumbnail and polling requests need authentication without renewing the session.
        skip_refresh = getattr(request, 'avatar_response', False) or getattr(request, 'skip_session_refresh', False)
        if skip_refresh and not request.session.modified:
            patch_vary_headers(response, ('Cookie',))
            return response
        return super().process_response(request, response)


class ServerAccessMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.login_account = None
        request.site_state = site_state() if request.path_info != '/healthz/' else None
        had_cookie = COOKIE in request.COOKIES
        if request.user.is_authenticated:
            account = Account.objects.filter(user=request.user).first()
            if valid_login(request, account):
                request.login_account = account
            else:
                logout(request)

        maintenance = request.site_state and request.site_state.maintenance
        access_routes = ('/login/', '/logout/', '/healthz/')
        has_learning_workspace = (
            request.path_info not in (*access_routes, '/my/desktop-sessions/revoke/', PRESENCE_PATH)
            and not request.path_info.startswith(('/control/', '/avatars/', '/api/desktop/'))
        )
        if maintenance and not is_owner(request.user) and request.path_info not in access_routes and not request.path_info.startswith('/api/desktop/'):
            if request.path_info.startswith('/api/'):
                response = JsonResponse({'error': '网站维护中，请稍后再试'}, status=503)
            else:
                response = render(request, 'maintenance.html', {'site': request.site_state}, status=503)
            response['Retry-After'] = '300'
        elif request.login_account and has_learning_workspace:
            changes_workspace = (
                request.method not in ('GET', 'HEAD', 'OPTIONS')
                and not request.path_info.startswith(('/api/login-popups/', '/api/learn-resume/', '/api/review-resume/'))
            )
            # Desktop snapshots and web edits must advance the workspace revision together.
            with transaction.atomic() if changes_workspace else nullcontext():
                with user_workspace(request.user.pk, is_owner(request.user)):
                    from .ai_gateway import sync_shared_models, sync_user_grants

                    sync_shared_models()
                    sync_user_grants()
                    response = self.get_response(request)
                if changes_workspace and response.status_code < 400 and not getattr(request, 'workspace_unchanged', False):
                    bump_workspace_sync_revision(request.login_account)
        else:
            response = self.get_response(request)

        if had_cookie and not request.login_account and COOKIE not in response.cookies:
            samesite = getattr(settings, 'SESSION_COOKIE_SAMESITE', 'Lax')
            response.delete_cookie(COOKIE, samesite=samesite)
        if not getattr(request, 'avatar_response', False):
            add_never_cache_headers(response)
        return response
