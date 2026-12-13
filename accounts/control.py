import logging
import sqlite3
from datetime import datetime, time, timedelta
from urllib.request import ProxyHandler, build_opener

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.contrib.auth.password_validation import validate_password
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import get_random_string
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_http_methods

from words.secret_vault import encrypt

from .activity import API_RETENTION, LOGIN_RETENTION, ONLINE_WINDOW, observe_api_call, online_account_count, prune_activity
from .ai_gateway import grant_key_source, https_endpoint, validate_key_target
from .announcement_content import render_announcement
from .auth import is_owner, lock_current_account, revoke_desktop_sessions
from .feedback import current_feedback
from .leaderboard import format_study_time, participating_accounts, workspace_study_stats
from .models import (
    Account, AccountEmailCode, Announcement, ApiCallEvent, EmailCode, IncentiveModel,
    LoginEvent, SharedModel, SharedUsage, SiteState, SupportMessage, TokenGrantApplication,
    UserTokenGrant, UserTokenUsage,
)
from .usernames import AccountUsernameField, username_exists


logger = logging.getLogger(__name__)


class AccountForm(forms.Form):
    username = AccountUsernameField()
    email = forms.EmailField(label='邮箱', max_length=150, required=False)
    password = forms.CharField(label='新密码', required=False, min_length=6, max_length=12,
                               error_messages={'min_length': '密码长度必须在 6 至 12 位之间。',
                                               'max_length': '密码长度必须在 6 至 12 位之间。'},
                               widget=forms.PasswordInput(attrs={'autocomplete': 'new-password', 'minlength': 6, 'maxlength': 12}),
                               help_text='新建时必填（6-12位）。编辑时留空保留原密码。')
    is_active = forms.BooleanField(label='正常可用（允许登录）', required=False, initial=True)
    ban_reason = forms.CharField(label='封禁原因', max_length=200, required=False,
                                 help_text='当账号被封禁（取消勾选正常可用）时向用户展示此原因。留空默认使用系统规范原因。')

    def __init__(self, *args, target=None, **kwargs):
        self.target = target
        super().__init__(*args, **kwargs)
        if not target:
            self.fields['password'].required = True
            self.fields['is_active'].initial = True
        else:
            self.fields['is_active'].initial = target.is_active
            account = getattr(target, 'account', None)
            if account:
                self.fields['ban_reason'].initial = account.ban_reason

    def clean_username(self):
        value = self.cleaned_data['username']
        if username_exists(value, exclude_id=self.target.pk if self.target else None):
            raise ValidationError('该用户名不可用。')
        return value

    def clean_email(self):
        value = self.cleaned_data['email'].lower()
        if value and Account.objects.filter(email=value, deleted_at__isnull=True).exclude(
            pk=self.target.pk if self.target else None,
        ).exists():
            raise ValidationError('该邮箱已被使用。')
        return value

    def clean(self):
        values = super().clean()
        if values.get('password'):
            candidate = get_user_model()(username=values.get('username', ''), email=values.get('email', ''))
            try:
                validate_password(values['password'], candidate)
            except ValidationError as error:
                self.add_error('password', error)
        return values

    def save(self, *, encoded_password=None):
        data = self.cleaned_data
        user = self.target or get_user_model()()
        user.username, user.email = data['username'], data['email']
        if data['password']:
            if encoded_password is None:
                user.set_password(data['password'])
            else:
                user.password = encoded_password
        if 'is_active' in data:
            user.is_active = data['is_active']
        user.save()
        account, _ = Account.objects.get_or_create(user=user)
        account_fields = []
        if account.email != (user.email or None) or data['password']:
            account.email = user.email or None
            account.login_id = ''
            account_fields.extend(['email', 'login_id'])
        if not user.is_active:
            account.login_id = ''
            account.ban_reason = data.get('ban_reason', '').strip() or '违反系统使用规范或账号异常'
            account_fields.extend(['login_id', 'ban_reason'])
        else:
            account.ban_reason = ''
            account_fields.append('ban_reason')
        account.save(update_fields=list(set(account_fields)))
        if data['password'] or not user.is_active:
            revoke_desktop_sessions(account)
        if user.email:
            EmailCode.objects.filter(email=user.email).delete()


class AnnouncementForm(forms.ModelForm):
    class Meta:
        model = Announcement
        fields = ['title', 'body', 'published']
        labels = {'title': '公告标题', 'body': '公告正文', 'published': '立即发布'}
        widgets = {'body': forms.Textarea(attrs={'rows': 12, 'aria-describedby': 'announcement-hint'})}


class SiteForm(forms.ModelForm):
    class Meta:
        model = SiteState
        fields = ['maintenance', 'message']
        labels = {'maintenance': '开启维护', 'message': '维护说明'}


class LeaderboardSettingsForm(forms.ModelForm):
    class Meta:
        model = SiteState
        fields = ['leaderboard_enabled']
        labels = {'leaderboard_enabled': '开放学习排行榜'}
        help_texts = {'leaderboard_enabled': '关闭后隐藏榜单，保留用户的参与设置。'}


class BoundModelKeyForm(forms.ModelForm):
    def clean(self):
        values = super().clean()
        if self.instance.pk and values.get('endpoint') and not values.get('secret'):
            try:
                validate_key_target(self.instance.endpoint, values['endpoint'])
            except ValueError as error:
                self.add_error('secret', str(error))
        return values


class SharedModelForm(BoundModelKeyForm):
    secret = forms.CharField(label='API 密钥', required=False, max_length=2000,
                             widget=forms.PasswordInput(attrs={'autocomplete': 'new-password'}),
                             help_text='初次添加必填，编辑留空保留原密钥。')

    class Meta:
        model = SharedModel
        fields = ['name', 'model_id', 'endpoint', 'vision', 'enabled', 'per_user_daily', 'daily_total']
        labels = {'name': '显示名称', 'model_id': '模型 ID', 'endpoint': '完整 HTTPS 接口地址',
                  'vision': '支持图片', 'enabled': '对用户开放', 'per_user_daily': '单人每日次数',
                  'daily_total': '全站每日次数'}

    def clean_endpoint(self):
        endpoint = self.cleaned_data['endpoint']
        try:
            https_endpoint(endpoint)
        except ValueError as error:
            raise ValidationError(str(error)) from error
        return endpoint

    def clean(self):
        values = super().clean()
        if not self.instance.pk and not values.get('secret'):
            self.add_error('secret', '请提供公共模型 API 密钥。')
        per_user, total = values.get('per_user_daily'), values.get('daily_total')
        if per_user is not None and total is not None and not 1 <= per_user <= total <= 100000:
            self.add_error('daily_total', '额度须满足 1 ≤ 单人每日次数 ≤ 全站每日次数 ≤ 100000。')
        return values

    def save(self, commit=True):
        if self.cleaned_data['secret']:
            self.instance.encrypted_key = encrypt(self.cleaned_data['secret'])
        return super().save(commit=commit)


class IncentiveModelForm(BoundModelKeyForm):
    secret = forms.CharField(label='API 密钥', required=False, max_length=2000,
                             widget=forms.PasswordInput(attrs={'autocomplete': 'new-password'}),
                             help_text='初次添加必填，编辑留空保留原密钥。')

    class Meta:
        model = IncentiveModel
        fields = ['name', 'model_id', 'endpoint', 'vision', 'enabled', 'default_daily_limit']
        labels = {'name': '显示名称', 'model_id': '模型 ID', 'endpoint': '完整 HTTPS 接口地址',
                  'vision': '支持图片', 'enabled': '可用状态', 'default_daily_limit': '默认每日调用上限'}

    def clean_endpoint(self):
        endpoint = self.cleaned_data['endpoint']
        try:
            https_endpoint(endpoint)
        except ValueError as error:
            raise ValidationError(str(error)) from error
        return endpoint

    def clean(self):
        values = super().clean()
        if not self.instance.pk and not values.get('secret'):
            self.add_error('secret', '请提供专属激励模型 API 密钥。')
        limit = values.get('default_daily_limit')
        if limit is not None and not (1 <= limit <= 100000):
            self.add_error('default_daily_limit', '默认每日调用上限须在 1 到 100000 之间。')
        return values

    def save(self, commit=True):
        if self.cleaned_data.get('secret'):
            self.instance.encrypted_key = encrypt(self.cleaned_data['secret'])
        return super().save(commit=commit)


def ordinary_accounts(request):
    return Account.objects.select_related('user').filter(deleted_at__isnull=True).exclude(user_id=request.user.pk)


class BatchUsersForm(forms.Form):
    rows = forms.CharField(
        label='用户名单', max_length=16000, widget=forms.Textarea(attrs={'rows': 10}),
        help_text='每行一个用户名，可在用户名后用空格或制表符追加邮箱。每批最多 50 人，每人生成独立初始密码。',
    )

    def clean_rows(self):
        lines = [line.split() for line in self.cleaned_data['rows'].splitlines() if line.strip()]
        if not 1 <= len(lines) <= 50:
            raise ValidationError('每批可创建 1 至 50 个账号。')
        forms_to_save, names, emails = [], set(), set()
        for number, fields in enumerate(lines, 1):
            if len(fields) > 2:
                raise ValidationError(f'第 {number} 行只能填写用户名和可选邮箱。')
            form = AccountForm({'username': fields[0], 'email': fields[1] if len(fields) == 2 else '',
                                'password': get_random_string(12), 'is_active': True})
            if not form.is_valid():
                errors = ' '.join(str(error) for values in form.errors.values() for error in values)
                raise ValidationError(f'第 {number} 行：{errors}')
            name = form.cleaned_data['username'].casefold()
            email = form.cleaned_data['email']
            if name in names or (email and email in emails):
                raise ValidationError(f'第 {number} 行与本批其他行的用户名或邮箱重复。')
            names.add(name)
            emails.add(email)
            forms_to_save.append(form)
        return forms_to_save


@require_http_methods(['GET', 'POST'])
@sensitive_variables('rows', 'hashes', 'row', 'encoded')
def batch_create_users(request):
    if not is_owner(request.user):
        raise PermissionDenied
    form = BatchUsersForm(request.POST if request.method == 'POST' else None)
    if request.method == 'POST' and form.is_valid():
        rows = form.cleaned_data['rows']
        hashes = [make_password(row.cleaned_data['password']) for row in rows]
        try:
            with transaction.atomic():
                lock_current_account(request)
                for row, encoded in zip(rows, hashes):
                    row.clean_username()
                    row.clean_email()
                    row.save(encoded_password=encoded)
        except (IntegrityError, ValidationError):
            form.add_error('rows', '用户名或邮箱已被占用，本批创建了 0 个账号。')
        else:
            return render(request, 'control_batch_users.html', {'credentials': [row.cleaned_data for row in rows]})
    return render(request, 'control_edit.html', {'form': form, 'title': '批量注册用户'})


def _delete_account(account):
    account.deleted_at = timezone.now()
    account.login_id = ''
    account.save(update_fields=['deleted_at', 'login_id'])
    revoke_desktop_sessions(account)
    account.user.is_active = False
    account.user.save(update_fields=['is_active'])
    if account.email:
        EmailCode.objects.filter(email=account.email).delete()
    AccountEmailCode.objects.filter(account=account).delete()
    account.token_grants.all().delete()
    account.grant_applications.all().delete()


@require_http_methods(['POST'])
def batch_delete_users(request):
    if not is_owner(request.user):
        raise PermissionDenied
    selected = request.POST.getlist('account_ids')
    if not 1 <= len(selected) <= 100 or any(not value.isascii() or not value.isdigit() or len(value) > 18 for value in selected):
        messages.error(request, '请选择 1 至 100 个普通账号。')
        return redirect('site_control')
    with transaction.atomic():
        lock_current_account(request)
        ids = {int(value) for value in selected}
        accounts = list(ordinary_accounts(request).filter(pk__in=ids, user__is_staff=False, user__is_superuser=False))
        if len(accounts) != len(ids):
            messages.error(request, '所选账号已变化或包含受保护账号，请重新选择。')
            return redirect('site_control')
        selection = [request.user.pk, sorted(ids)]
        salt = 'control.batch-delete'
        confirmation = request.POST.get('confirmation')
        if not confirmation:
            return render(request, 'control_batch_users.html', {
                'selected': accounts, 'confirmation': signing.dumps(selection, salt=salt),
            })
        try:
            confirmed = signing.loads(confirmation, salt=salt, max_age=600)
        except signing.BadSignature:
            confirmed = None
        if confirmed != selection:
            messages.error(request, '删除确认已失效，请重新选择。')
            return redirect('site_control')
        for account in accounts:
            _delete_account(account)
    messages.success(request, f'已删除 {len(accounts)} 个账号。')
    return redirect('site_control')


def _online_summary(request, accounts, now):
    return {
        'count': 0 if request.site_state and request.site_state.maintenance else online_account_count(accounts, now),
        'updated_at': timezone.localtime(now).strftime('%H:%M:%S'),
    }


@require_http_methods(['GET'])
def online(request):
    if not is_owner(request.user):
        raise PermissionDenied
    request.skip_session_refresh = True
    return JsonResponse(_online_summary(request, ordinary_accounts(request), timezone.now()))


@require_http_methods(['POST'])
def registration_settings(request):
    if not is_owner(request.user):
        raise PermissionDenied
    enabled = request.POST.get('enabled')
    if enabled not in ('0', '1'):
        return HttpResponseBadRequest('无效的注册状态。')
    with transaction.atomic():
        site, _ = SiteState.objects.select_for_update().get_or_create(pk=1)
        site.registration_open = enabled == '1'
        site.save(update_fields=['registration_open'])
    messages.success(request, '已开放公开注册。' if site.registration_open else '已关闭公开注册。')
    return redirect(f"{reverse('site_control')}#registration")


def _activity_charts(accounts, now):
    today = timezone.localdate(now)
    first_day = today - timedelta(days=6)
    dates = [first_day + timedelta(days=offset) for offset in range(7)]
    start = timezone.make_aware(datetime.combine(first_day, time.min))
    login_events = LoginEvent.objects.filter(
        account__in=accounts, created_at__range=(start, now), result=LoginEvent.Result.SUCCESS,
    )
    api_events = ApiCallEvent.objects.filter(created_at__range=(start, now)).exclude(source=ApiCallEvent.Source.PROBE)
    charts = []
    for title, unit, events, count in (
        ('每日登录人数', '位', login_events, Count('account_id', distinct=True)),
        ('每日 AI 请求量', '次', api_events, Count('pk')),
    ):
        counts = dict(events.order_by().values(day=TruncDate('created_at'))
                      .annotate(total=count).values_list('day', 'total'))
        charts.append({
            'title': title, 'unit': unit, 'peak': max(counts.values(), default=0) or 1,
            'days': [(day, counts.get(day, 0)) for day in dates],
        })
    return charts


@require_http_methods(['GET'])
def home(request):
    if not is_owner(request.user):
        raise PermissionDenied
    query = request.GET.get('q', '').strip()[:150]
    now = timezone.now()
    current_accounts = ordinary_accounts(request)
    accounts = current_accounts.prefetch_related('token_grants')
    overview = accounts.aggregate(
        total=Count('pk'),
        active=Count('pk', filter=Q(user__is_active=True)),
        banned=Count('pk', filter=Q(user__is_active=False)),
        recent=Count('pk', filter=Q(user__last_login__gte=now - timedelta(days=7))),
    )
    pending_applications = list(TokenGrantApplication.objects.filter(
        account__in=current_accounts, status=TokenGrantApplication.Status.PENDING,
    ).select_related('account__user'))
    pending_app_user_ids = {app.account_id for app in pending_applications}

    status_options = {
        '': '全部状态',
        'active': '正常',
        'banned': '已封禁',
        'joined': '已加入排行',
        'pending_grant': '待审核专属Token申请',
        'has_grant': '已配置专属Token',
    }
    account_status = request.GET.get('status', '')
    if account_status not in status_options:
        account_status = ''
    if account_status:
        filters = {
            'active': Q(user__is_active=True),
            'banned': Q(user__is_active=False),
            'joined': Q(user__is_active=True, leaderboard_opt_in=True),
            'pending_grant': Q(pk__in=pending_app_user_ids),
            'has_grant': Q(token_grants__isnull=False),
        }
        if account_status == 'has_grant':
            accounts = accounts.filter(filters[account_status]).distinct()
        else:
            accounts = accounts.filter(filters[account_status])
    if query:
        accounts = accounts.filter(Q(user__username__icontains=query) | Q(email__icontains=query))
    default_page_size = 20
    page_size_options = [10, 20, 50, 100]
    try:
        page_size = int(request.GET.get('page_size', default_page_size))
        if page_size not in page_size_options:
            page_size = default_page_size
    except (ValueError, TypeError):
        page_size = default_page_size

    paginator = Paginator(accounts.order_by('-pk'), page_size)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    elided_pages = list(paginator.get_elided_page_range(page_obj.number, on_each_side=2, on_ends=1)) if paginator.num_pages > 1 else []

    today = timezone.localdate(now)
    usage = SharedUsage.objects.filter(day__range=(today - timedelta(days=6), today)).values('model_id').annotate(
        today_count=Sum('count', filter=Q(day=today), default=0),
        week_count=Sum('count', default=0),
    )
    usage_by_model = {row['model_id']: row for row in usage}
    shared_models = list(SharedModel.objects.defer('encrypted_key').order_by('name', 'pk'))
    total_today_ai_calls = 0
    for model in shared_models:
        totals = usage_by_model.get(model.pk, {})
        model.today_count = totals.get('today_count', 0)
        model.week_count = totals.get('week_count', 0)
        total_today_ai_calls += model.today_count

    incentive_models = list(IncentiveModel.objects.defer('encrypted_key').order_by('name', 'pk'))
    enabled_grants = UserTokenGrant.objects.filter(account__in=current_accounts, enabled=True)
    grant_counts = dict(enabled_grants.filter(incentive_model__isnull=False).values('incentive_model_id')
                        .annotate(cnt=Count('account_id', distinct=True)).values_list('incentive_model_id', 'cnt'))
    for im in incentive_models:
        im.grant_count = grant_counts.get(im.pk, 0)

    for acc in page_obj:
        acc.has_pending_grant_application = acc.pk in pending_app_user_ids

    pending_feedback = current_feedback().filter(resolved_at__isnull=True).count()
    active_rate = round(overview['active'] * 100 / overview['total']) if overview['total'] else 0
    total_grant_users_count = enabled_grants.order_by().values('account_id').distinct().count()
    total_active_grants_count = enabled_grants.count()
    pending_total = len(pending_applications) + pending_feedback

    return render(request, 'control_home.html', {
        'accounts': page_obj,
        'page_size': page_size,
        'page_size_options': page_size_options,
        'elided_pages': elided_pages,
        'query': query,
        'overview': overview,
        'active_rate': active_rate,
        'online': _online_summary(request, current_accounts, now),
        'online_window_minutes': ONLINE_WINDOW // timedelta(minutes=1),
        'activity_charts': _activity_charts(current_accounts, now),
        'leaderboard_participants': participating_accounts().count(),
        'account_status': account_status,
        'status_options': status_options,
        'announcements': Announcement.objects.all(),
        'pending_feedback': pending_feedback,
        'pending_total': pending_total,
        'shared_models': shared_models,
        'incentive_models': incentive_models,
        'total_today_ai_calls': total_today_ai_calls,
        'total_grant_users_count': total_grant_users_count,
        'total_active_grants_count': total_active_grants_count,
        'pending_grant_applications_count': len(pending_applications),
        'pending_grant_applications': pending_applications,
        'site': request.site_state,
        'registration_open': request.site_state is None or request.site_state.registration_open,
    })


@require_http_methods(['GET'])
def feedback_inbox(request):
    if not is_owner(request.user):
        raise PermissionDenied
    show_resolved = request.GET.get('status') == 'resolved'
    feedback = current_feedback().filter(resolved_at__isnull=not show_resolved).select_related('account__user').order_by('-pk')
    page = Paginator(feedback, 20).get_page(request.GET.get('page'))
    return render(request, 'control_feedback.html', {'feedback': page, 'show_resolved': show_resolved})


@require_http_methods(['GET'])
def activity(request, kind):
    if not is_owner(request.user):
        raise PermissionDenied
    now = timezone.now()
    prune_activity(now)
    is_api = kind == 'api'
    model, retention = (ApiCallEvent, API_RETENTION) if is_api else (LoginEvent, LOGIN_RETENTION)
    events = model.objects.filter(created_at__gte=now - retention, account__deleted_at__isnull=True)
    account = None
    account_id = request.GET.get('account', '')
    if account_id:
        if not account_id.isascii() or not account_id.isdigit() or len(account_id) > 19:
            raise Http404
        account = get_object_or_404(ordinary_accounts(request), pk=account_id)
        events = events.filter(account=account)
    summary = events.aggregate(total=Count('pk'), succeeded=Count('pk', filter=Q(result=model.Result.SUCCESS)))

    result = request.GET.get('result', '')
    if result in model.Result.values:
        events = events.filter(result=result)
    else:
        result = ''
    source = ''
    query = ''
    if is_api:
        source = request.GET.get('source', '')
        if source in ApiCallEvent.Source.values:
            events = events.filter(source=source)
        else:
            source = ''
    else:
        query = request.GET.get('q', '').strip()[:150]
        if query:
            events = events.filter(username__icontains=query)

    page = Paginator(events.order_by('-created_at', '-pk'), 25).get_page(request.GET.get('page'))
    return render(request, 'control_activity.html', {
        'is_api': is_api, 'events': page, 'summary': summary, 'account_filter': account,
        'unsuccessful': summary['total'] - summary['succeeded'],
        'retention_days': retention.days, 'result_options': model.Result.choices, 'result': result,
        'source_options': ApiCallEvent.Source.choices, 'source': source, 'query': query,
    })


@require_http_methods(['GET'])
def user_details(request, pk):
    if not is_owner(request.user):
        raise PermissionDenied
    account = get_object_or_404(ordinary_accounts(request), pk=pk)
    now = timezone.now()
    prune_activity(now)
    today = timezone.localdate(now)
    zone = timezone.get_default_timezone()
    start = datetime.combine(today - timedelta(days=6), time.min, tzinfo=zone)
    end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=zone)
    stats = None
    try:
        practiced, seconds, new_words = workspace_study_stats(account, start, end, include_details=True)
        stats = {'practiced': practiced, 'duration': format_study_time(seconds), 'new_words': new_words}
    except (sqlite3.Error, DatabaseError):
        logger.exception('Could not read learning statistics for account %s', account.pk)
    return render(request, 'control_user_details.html', {
        'account': account, 'stats': stats,
        'api_events': ApiCallEvent.objects.filter(account=account, created_at__gte=now - API_RETENTION)
                      .order_by('-created_at', '-pk')[:5],
        'login_events': LoginEvent.objects.filter(account=account, created_at__gte=now - LOGIN_RETENTION)
                        .order_by('-created_at', '-pk')[:5],
    })


@require_http_methods(['POST'])
def feedback_status(request, pk):
    if not is_owner(request.user):
        raise PermissionDenied
    operation = request.POST.get('operation')
    if operation not in {'resolve', 'reopen', 'reply', 'toggle_public'}:
        raise Http404
    with transaction.atomic():
        entry = get_object_or_404(current_feedback().select_for_update(), pk=pk)
        updated_fields = []
        if operation == 'reply':
            reply_text = request.POST.get('admin_reply', '').strip()[:3000]
            if reply_text:
                entry.admin_reply = reply_text
                entry.replied_at = timezone.now()
                entry.resolved_at = timezone.now()
                entry.is_read = False
                updated_fields.extend(['admin_reply', 'replied_at', 'resolved_at', 'is_read'])
                messages.success(request, f'已回复用户「{entry.account.user.username}」并标为已处理。')
            if entry.category != SupportMessage.Category.EMAIL_ACCESS and (
                'has_public_field' in request.POST or 'is_public' in request.POST
            ):
                entry.is_public = request.POST.get('is_public') in ('true', '1', 'on')
                updated_fields.append('is_public')
        elif operation == 'toggle_public':
            if entry.category == SupportMessage.Category.EMAIL_ACCESS:
                raise PermissionDenied
            entry.is_public = not entry.is_public
            updated_fields.append('is_public')
            messages.success(request, f'已{"公开" if entry.is_public else "设为私密"}该留言。')
        elif operation == 'resolve':
            if entry.resolved_at is None:
                entry.resolved_at = timezone.now()
                updated_fields.append('resolved_at')
            reply_text = request.POST.get('admin_reply', '').strip()[:3000]
            if reply_text:
                entry.admin_reply = reply_text
                entry.replied_at = timezone.now()
                entry.is_read = False
                updated_fields.extend(['admin_reply', 'replied_at', 'is_read'])
            messages.success(request, '留言已标为已处理。')
        elif operation == 'reopen':
            if entry.resolved_at is not None:
                entry.resolved_at = None
                updated_fields.append('resolved_at')
            messages.success(request, '留言已移回待处理。')
        if updated_fields:
            entry.save(update_fields=list(set(updated_fields)))
    inbox = reverse('control_feedback')
    from_status = request.POST.get('from_status')
    if from_status == 'resolved':
        return redirect(f'{inbox}?status=resolved')
    elif from_status == 'pending':
        return redirect(inbox)
    return redirect(f'{inbox}?status=resolved' if operation == 'reopen' else inbox)


@require_http_methods(['POST'])
def preview_announcement(request):
    if not is_owner(request.user):
        raise PermissionDenied
    body = request.POST.get('body', '')
    if len(body) > Announcement._meta.get_field('body').max_length:
        return JsonResponse({'error': '公告正文最多 3000 个字符。'}, status=400)
    return JsonResponse({'html': render_announcement(body)})


@require_http_methods(['GET', 'POST'])
def edit(request, section, pk=None):
    if not is_owner(request.user):
        raise PermissionDenied
    with transaction.atomic():
        submitted = request.POST if request.method == 'POST' else None
        if section == 'users':
            account = get_object_or_404(ordinary_accounts(request), pk=pk) if pk is not None else None
            target = account.user if account else None
            initial = {
                'username': target.username if target else '',
                'email': account.email if account else '',
                'is_active': target.is_active if target else True,
                'ban_reason': account.ban_reason if account else '',
            }
            form = AccountForm(submitted, target=target, initial=initial)
            title = '编辑用户' if target else '创建用户'
        elif section in ('announcement', 'model', 'incentive_model'):
            if section == 'announcement':
                model, form_type, title = Announcement, AnnouncementForm, '发布或修改公告'
            elif section == 'model':
                model, form_type, title = SharedModel, SharedModelForm, '配置公共 AI 模型'
            else:
                model, form_type, title = IncentiveModel, IncentiveModelForm, '配置专属激励 AI 模型'
            instance = get_object_or_404(model, pk=pk) if pk is not None else None
            form = form_type(submitted, instance=instance)
        elif section == 'site' and pk is None:
            form = SiteForm(submitted, instance=SiteState.objects.get(pk=1))
            title = '网站维护'
        elif section == 'leaderboard' and pk is None:
            form = LeaderboardSettingsForm(submitted, instance=SiteState.objects.get(pk=1))
            title = '排行榜设置'
        else:
            raise Http404
        if submitted is not None and form.is_valid():
            form.save()
            messages.success(request, '已保存。')
            if section == 'leaderboard':
                return redirect(f"{reverse('site_control')}#leaderboard")
            return redirect('site_control')
    return render(request, 'control_edit.html', {'form': form, 'title': title, 'section': section})


@require_http_methods(['POST'])
def action(request, section, pk):
    if not is_owner(request.user):
        raise PermissionDenied
    operation = request.POST.get('operation')
    with transaction.atomic():
        if section == 'users' and operation in {'ban', 'unban', 'delete'}:
            account = get_object_or_404(ordinary_accounts(request), pk=pk)
            account.login_id = ''
            account_fields = ['login_id']
            if operation == 'delete':
                _delete_account(account)
                messages.success(request, '已删除。')
                return redirect('site_control')
            elif operation == 'ban':
                ban_reason = request.POST.get('ban_reason', '').strip()[:200]
                account.ban_reason = ban_reason or '违反系统使用规范或账号异常'
                account_fields.append('ban_reason')
                revoke_desktop_sessions(account)
            elif operation == 'unban':
                account.ban_reason = ''
                account_fields.append('ban_reason')
            account.save(update_fields=account_fields)
            account.user.is_active = operation == 'unban'
            account.user.save(update_fields=['is_active'])
        elif section in {'announcement', 'model', 'incentive_model'} and operation == 'delete':
            if section == 'announcement':
                model = Announcement
            elif section == 'model':
                model = SharedModel
            else:
                model = IncentiveModel
            get_object_or_404(model, pk=pk).delete()
        else:
            raise Http404
    messages.success(request, {'ban': '账号已封禁。', 'unban': '账号已解封。', 'delete': '已删除。'}[operation])
    return redirect('site_control')


@require_http_methods(['POST'])
def test_shared_model(request, pk):
    if not is_owner(request.user):
        raise PermissionDenied
    import json
    import urllib.request
    from words.secret_vault import decrypt
    from words.views import build_ai_headers, _ai_first_choice, _ai_parse_json_body, resolve_ai_endpoint
    from .ai_gateway import PublicHTTPSHandler, NoRedirects

    shared = get_object_or_404(SharedModel, pk=pk)
    try:
        api_key = decrypt(shared.encrypted_key)
    except Exception as e:
        return JsonResponse({'error': f'密钥解密失败: {e}'}, status=400)

    target_endpoint = resolve_ai_endpoint('', shared.endpoint)
    try:
        https_endpoint(target_endpoint)
    except ValueError as e:
        return JsonResponse({'error': str(e)}, status=400)

    payload = {
        'model': shared.model_id,
        'max_tokens': 1,
        'messages': [{'role': 'user', 'content': 'ping'}],
    }
    req = urllib.request.Request(
        target_endpoint,
        data=json.dumps(payload).encode('utf-8'),
        headers=build_ai_headers(api_key),
        method='POST',
    )
    try:
        with observe_api_call(ApiCallEvent.Source.PROBE, shared.name, account_id=request.user.pk) as set_http_status:
            opener = build_opener(ProxyHandler({}), PublicHTTPSHandler(), NoRedirects())
            with opener.open(req, timeout=15) as resp:
                set_http_status(resp)
                raw = resp.read(5 * 1024 * 1024 + 1)
            _ai_first_choice(_ai_parse_json_body(raw))
        return JsonResponse({'success': True, 'message': '连接成功，密钥有效！'})
    except urllib.error.HTTPError as e:
        body = e.read(4096).decode('utf-8', 'ignore')
        return JsonResponse({'error': f'连接失败 (HTTP {e.code}): {body[:200]}'}, status=502)
    except Exception as e:
        return JsonResponse({'error': f'连接失败: {e}'}, status=502)


@require_http_methods(['POST'])
def test_incentive_model(request, pk):
    if not is_owner(request.user):
        raise PermissionDenied
    import json
    import urllib.request
    from words.secret_vault import decrypt
    from words.views import build_ai_headers, _ai_first_choice, _ai_parse_json_body, resolve_ai_endpoint
    from .ai_gateway import PublicHTTPSHandler, NoRedirects

    incentive = get_object_or_404(IncentiveModel, pk=pk)
    try:
        api_key = decrypt(incentive.encrypted_key)
    except Exception as e:
        return JsonResponse({'error': f'密钥解密失败: {e}'}, status=400)

    target_endpoint = resolve_ai_endpoint('', incentive.endpoint)
    try:
        https_endpoint(target_endpoint)
    except ValueError as e:
        return JsonResponse({'error': str(e)}, status=400)

    payload = {
        'model': incentive.model_id,
        'max_tokens': 1,
        'messages': [{'role': 'user', 'content': 'ping'}],
    }
    req = urllib.request.Request(
        target_endpoint,
        data=json.dumps(payload).encode('utf-8'),
        headers=build_ai_headers(api_key),
        method='POST',
    )
    try:
        with observe_api_call(ApiCallEvent.Source.PROBE, f'激励模型:{incentive.name}'[:100], account_id=request.user.pk) as set_http_status:
            opener = build_opener(ProxyHandler({}), PublicHTTPSHandler(), NoRedirects())
            with opener.open(req, timeout=15) as resp:
                set_http_status(resp)
                raw = resp.read(5 * 1024 * 1024 + 1)
            _ai_first_choice(_ai_parse_json_body(raw))
        return JsonResponse({'success': True, 'message': '连接成功，密钥有效！'})
    except urllib.error.HTTPError as e:
        body = e.read(4096).decode('utf-8', 'ignore')
        return JsonResponse({'error': f'连接失败 (HTTP {e.code}): {body[:200]}'}, status=502)
    except Exception as e:
        return JsonResponse({'error': f'连接失败: {e}'}, status=502)


@require_http_methods(['GET', 'POST'])
def user_token(request, pk):
    if not is_owner(request.user):
        raise PermissionDenied
    import json
    if request.method == 'GET':
        account = get_object_or_404(ordinary_accounts(request), pk=pk)
        now = timezone.now()
        today = timezone.localdate(now)
        zone = timezone.get_default_timezone()
        start = datetime.combine(today - timedelta(days=6), time.min, tzinfo=zone)
        end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=zone)
        stats = None
        try:
            practiced, seconds, new_words = workspace_study_stats(account, start, end, include_details=True)
            stats = {'practiced': practiced, 'duration': format_study_time(seconds), 'new_words': new_words}
        except (sqlite3.Error, DatabaseError):
            logger.exception('Could not read learning statistics for account %s', account.pk)

        grants = []
        for g in account.token_grants.select_related('shared_model', 'incentive_model').all().order_by('-updated_at', '-pk'):
            today_count = g.usages.filter(day=today).values_list('count', flat=True).first() or 0
            grants.append({
                'id': g.pk,
                'name': g.name,
                'model_id': g.model_id,
                'endpoint': g.endpoint,
                'daily_limit': g.daily_limit,
                'today_count': today_count,
                'remaining': max(0, g.daily_limit - today_count),
                'enabled': g.enabled,
                'shared_model_id': g.shared_model_id,
                'shared_model_name': g.shared_model.name if g.shared_model else '',
                'incentive_model_id': g.incentive_model_id,
                'incentive_model_name': g.incentive_model.name if g.incentive_model else '',
                'has_custom_key': bool(g.encrypted_key),
                'created_at': g.created_at.strftime('%Y-%m-%d %H:%M'),
            })

        incentive_models = [
            {
                'id': f'incentive_{m.pk}',
                'raw_id': m.pk,
                'kind': 'incentive',
                'name': m.name,
                'model_id': m.model_id,
                'endpoint': m.endpoint,
                'vision': m.vision,
                'enabled': m.enabled,
                'default_daily_limit': m.default_daily_limit,
            }
            for m in IncentiveModel.objects.defer('encrypted_key').order_by('name', 'pk')
        ]

        shared_models = [
            {
                'id': f'shared_{m.pk}',
                'raw_id': m.pk,
                'kind': 'shared',
                'name': m.name,
                'model_id': m.model_id,
                'endpoint': m.endpoint,
                'vision': m.vision,
                'enabled': m.enabled,
                'default_daily_limit': m.per_user_daily,
            }
            for m in SharedModel.objects.defer('encrypted_key').order_by('name', 'pk')
        ]

        from words.models import AIModel
        my_models = [
            {
                'id': f'my_{m.pk}',
                'raw_id': m.pk,
                'kind': 'my',
                'name': m.display_name or m.model_id,
                'model_id': m.model_id,
                'endpoint': m.endpoint or (m.base_url.rstrip('/') + '/chat/completions' if m.base_url else ''),
                'vision': m.vision,
                'enabled': m.enabled,
                'default_daily_limit': 50,
            }
            for m in AIModel.objects.filter(shared_model_id=None, grant_id=None).order_by('id')
        ]

        app_obj = account.grant_applications.filter(status=TokenGrantApplication.Status.PENDING).first()
        pending_app = None
        if app_obj:
            pending_app = {
                'id': app_obj.pk,
                'reason': app_obj.reason,
                'admin_reply': app_obj.admin_reply or '',
                'created_at': app_obj.created_at.strftime('%Y-%m-%d %H:%M'),
            }
        latest_app_obj = account.grant_applications.order_by('-created_at').first()
        latest_app = None
        if latest_app_obj and (not app_obj or latest_app_obj.pk != app_obj.pk):
            latest_app = {
                'id': latest_app_obj.pk,
                'status': latest_app_obj.status,
                'status_display': latest_app_obj.get_status_display(),
                'reason': latest_app_obj.reason,
                'admin_reply': latest_app_obj.admin_reply or '',
                'reviewed_at': latest_app_obj.reviewed_at.strftime('%Y-%m-%d %H:%M') if latest_app_obj.reviewed_at else '',
                'created_at': latest_app_obj.created_at.strftime('%Y-%m-%d %H:%M'),
            }

        return JsonResponse({
            'user': {
                'id': account.pk,
                'username': account.user.username,
                'email': account.email or '未绑定',
                'is_active': account.user.is_active,
                'ban_reason': account.ban_reason or '',
                'date_joined': account.user.date_joined.strftime('%Y-%m-%d %H:%M') if account.user.date_joined else '',
                'last_login': account.user.last_login.strftime('%Y-%m-%d %H:%M') if account.user.last_login else '暂无记录',
                'stats': stats,
            },
            'grants': grants,
            'shared_models': shared_models,
            'incentive_models': incentive_models,
            'my_models': my_models,
            'pending_application': pending_app,
            'latest_application': latest_app,
            'warning_text': '如发现用技术手段获取apikey将其用于其他将永久封禁用户',
        })

    # POST
    try:
        data = json.loads(request.body)
    except Exception:
        data = request.POST

    operation = data.get('operation', 'save')
    with transaction.atomic():
        account = get_object_or_404(ordinary_accounts(request).select_for_update(), pk=pk)
        if operation == 'save':
            grant_id = data.get('grant_id')
            mode = data.get('mode', 'preset')
            daily_limit_raw = data.get('daily_limit', 50)
            try:
                daily_limit = int(daily_limit_raw)
                if not (1 <= daily_limit <= 100000):
                    raise ValueError
            except (ValueError, TypeError):
                return JsonResponse({'error': '每日请求限制须在 1 到 100000 之间。'}, status=400)

            enabled = data.get('enabled', True)
            if isinstance(enabled, str):
                enabled = enabled.lower() in ('true', '1', 'on')
            else:
                enabled = bool(enabled)

            if mode == 'preset':
                preset_val = str(data.get('preset_choice') or data.get('shared_model_id') or '').strip()
                if not preset_val:
                    return JsonResponse({'error': '请在 API 列表中选取一个模型。'}, status=400)

                shared = None
                target_inc = None
                source_secret = ''
                default_name = ''
                default_model_id = ''
                default_endpoint = ''

                if preset_val.startswith('incentive_'):
                    inc_id = int(preset_val.split('_', 1)[1])
                    target_inc = get_object_or_404(IncentiveModel, pk=inc_id)
                    default_name = target_inc.name
                    default_model_id = target_inc.model_id
                    default_endpoint = target_inc.endpoint
                elif preset_val.startswith('my_'):
                    from words.models import AIModel
                    from words.views import _model_plain_key
                    my_id = int(preset_val.split('_', 1)[1])
                    my_m = get_object_or_404(AIModel, pk=my_id)
                    default_name = my_m.display_name or my_m.model_id
                    default_model_id = my_m.model_id
                    default_endpoint = my_m.endpoint or (my_m.base_url.rstrip('/') + '/chat/completions' if my_m.base_url else '')
                    source_secret = _model_plain_key(my_m)
                else:
                    shared_id = int(preset_val.split('_', 1)[1]) if preset_val.startswith('shared_') else int(preset_val)
                    shared = get_object_or_404(SharedModel, pk=shared_id)
                    default_name = shared.name
                    default_model_id = shared.model_id
                    default_endpoint = shared.endpoint

                secret = (data.get('secret') or '').strip()
                name = (data.get('name') or default_name).strip()[:100]
                model_id = (data.get('model_id') or default_model_id).strip()[:100]
                endpoint = (data.get('endpoint') or default_endpoint).strip()[:500]
                grant = (get_object_or_404(account.token_grants.select_for_update(), pk=grant_id)
                         if grant_id else UserTokenGrant(account=account))
                keep_override = (grant.pk and grant.encrypted_key and not preset_val.startswith('my_')
                                 and grant.shared_model == shared and grant.incentive_model == target_inc)
                try:
                    https_endpoint(endpoint)
                    if not secret:
                        validate_key_target(grant.endpoint if keep_override else default_endpoint, endpoint)
                except ValueError as error:
                    return JsonResponse({'error': str(error)}, status=400)
                if secret:
                    grant.encrypted_key = encrypt(secret)
                elif not keep_override:
                    grant.encrypted_key = encrypt(source_secret) if preset_val.startswith('my_') and source_secret else ''
                grant.shared_model = shared
                grant.incentive_model = target_inc
                grant.name = name
                grant.model_id = model_id
                grant.endpoint = endpoint
                grant.daily_limit = daily_limit
                grant.enabled = enabled
                grant.save()
            elif mode == 'custom':
                name = (data.get('name') or '专属激励模型').strip()[:100]
                model_id = (data.get('model_id') or '').strip()[:100]
                endpoint = (data.get('endpoint') or '').strip()[:500]
                secret = (data.get('secret') or '').strip()

                if not model_id:
                    return JsonResponse({'error': '请填写模型 ID。'}, status=400)
                try:
                    https_endpoint(endpoint)
                except ValueError as err:
                    return JsonResponse({'error': str(err)}, status=400)

                if grant_id:
                    grant = get_object_or_404(account.token_grants.select_for_update(), pk=grant_id)
                    if not secret:
                        if not grant.encrypted_key:
                            return JsonResponse({'error': '切换为自定义模型时请提供密钥。'}, status=400)
                        try:
                            validate_key_target(grant.endpoint, endpoint)
                        except ValueError as error:
                            return JsonResponse({'error': str(error)}, status=400)
                    grant.shared_model = None
                    grant.incentive_model = None
                    grant.name = name
                    grant.model_id = model_id
                    grant.endpoint = endpoint
                    if secret:
                        grant.encrypted_key = encrypt(secret)
                    grant.daily_limit = daily_limit
                    grant.enabled = enabled
                    grant.save()
                else:
                    if not secret:
                        return JsonResponse({'error': '添加自定义模型时必须填写 API Key。'}, status=400)
                    grant = UserTokenGrant.objects.create(
                        account=account, shared_model=None, incentive_model=None, name=name, model_id=model_id,
                        endpoint=endpoint, encrypted_key=encrypt(secret), daily_limit=daily_limit, enabled=enabled,
                    )
            else:
                return JsonResponse({'error': '未知的分配方式。'}, status=400)

            # Auto approve pending application if exists, and save admin reply
            admin_reply = data.get('admin_reply', '').strip()[:1000]
            pending_apps = account.grant_applications.filter(status=TokenGrantApplication.Status.PENDING)
            if pending_apps.exists():
                update_fields = {
                    'status': TokenGrantApplication.Status.APPROVED,
                    'reviewed_at': timezone.now(),
                    'is_read': False,
                }
                if admin_reply:
                    update_fields['admin_reply'] = admin_reply
                pending_apps.update(**update_fields)
            elif admin_reply:
                latest = account.grant_applications.order_by('-created_at').first()
                if latest:
                    latest.admin_reply = admin_reply
                    latest.is_read = False
                    latest.save(update_fields=['admin_reply', 'is_read'])

            return JsonResponse({'success': True, 'message': '已保存专属激励 Token 配置并通知用户。'})

        elif operation == 'delete':
            grant_id = data.get('grant_id')
            if not grant_id:
                return JsonResponse({'error': '未指定要删除的 Token。'}, status=400)
            grant = get_object_or_404(account.token_grants, pk=grant_id)
            grant.delete()
            return JsonResponse({'success': True, 'message': '已收回并取消该专属激励 Token。'})

        elif operation == 'revoke_all':
            count = account.token_grants.count()
            account.token_grants.all().delete()
            return JsonResponse({'success': True, 'message': f'已成功取消并收回该用户的全部 {count} 个专属激励 Token。'})

        elif operation == 'reject_application':
            admin_reply = data.get('admin_reply', '').strip()[:1000]
            update_fields = {
                'status': TokenGrantApplication.Status.REJECTED,
                'reviewed_at': timezone.now(),
                'is_read': False,
            }
            if admin_reply:
                update_fields['admin_reply'] = admin_reply
            account.grant_applications.filter(status=TokenGrantApplication.Status.PENDING).update(**update_fields)
            return JsonResponse({'success': True, 'message': '已驳回该用户的专属激励申请并同步回复说明。'})

        elif operation == 'toggle':
            grant_id = data.get('grant_id')
            grant = get_object_or_404(account.token_grants.select_for_update(), pk=grant_id)
            grant.enabled = not grant.enabled
            grant.save(update_fields=['enabled'])
            return JsonResponse({'success': True, 'enabled': grant.enabled,
                                 'message': '已启用该 Token' if grant.enabled else '已停用该 Token'})

        return JsonResponse({'error': '无效的操作类型。'}, status=400)


@require_http_methods(['POST'])
def test_user_token(request, pk):
    if not is_owner(request.user):
        raise PermissionDenied
    import json
    import urllib.request
    from urllib.error import HTTPError
    from words.secret_vault import decrypt
    from words.views import build_ai_headers, _ai_first_choice, _ai_parse_json_body, resolve_ai_endpoint
    from .ai_gateway import PublicHTTPSHandler, NoRedirects

    account = get_object_or_404(ordinary_accounts(request), pk=pk)
    try:
        data = json.loads(request.body)
    except Exception:
        data = request.POST

    grant_id = data.get('grant_id')
    secret = (data.get('secret') or '').strip()
    endpoint = (data.get('endpoint') or '').strip()
    model_id = (data.get('model_id') or '').strip()
    mode = data.get('mode', 'preset')

    api_key = secret
    stored_endpoint = None

    if grant_id and not api_key:
        grant = get_object_or_404(account.token_grants, pk=grant_id)
        if not endpoint:
            endpoint = grant.endpoint
        if not model_id:
            model_id = grant.model_id
        source = grant_key_source(grant)
        if source and source.encrypted_key:
            stored_endpoint = source.endpoint
            api_key = decrypt(source.encrypted_key)

    if not api_key and mode == 'preset':
        preset_val = str(data.get('preset_choice') or data.get('shared_model_id') or '').strip()
        if preset_val.startswith('incentive_'):
            inc_id = int(preset_val.split('_', 1)[1])
            inc = get_object_or_404(IncentiveModel, pk=inc_id)
            api_key = decrypt(inc.encrypted_key) if inc.encrypted_key else ''
            stored_endpoint = inc.endpoint
            if not endpoint:
                endpoint = inc.endpoint
            if not model_id:
                model_id = inc.model_id
        elif preset_val.startswith('my_'):
            from words.models import AIModel
            from words.views import _model_plain_key
            my_id = int(preset_val.split('_', 1)[1])
            my_m = get_object_or_404(AIModel, pk=my_id)
            api_key = _model_plain_key(my_m)
            stored_endpoint = resolve_ai_endpoint(my_m.base_url, my_m.endpoint)
            if not endpoint:
                endpoint = my_m.endpoint or (my_m.base_url.rstrip('/') + '/chat/completions' if my_m.base_url else '')
            if not model_id:
                model_id = my_m.model_id
        elif preset_val:
            shared_id = int(preset_val.split('_', 1)[1]) if preset_val.startswith('shared_') else int(preset_val)
            shared = get_object_or_404(SharedModel, pk=shared_id)
            api_key = decrypt(shared.encrypted_key) if shared.encrypted_key else ''
            stored_endpoint = shared.endpoint
            if not endpoint:
                endpoint = shared.endpoint
            if not model_id:
                model_id = shared.model_id

    if not api_key:
        return JsonResponse({'error': '未找到有效的 API Key，请选择已配置密钥的模型或手动填写。'}, status=400)
    if not endpoint or not model_id:
        return JsonResponse({'error': '接口地址和模型 ID 不能为空。'}, status=400)

    target_endpoint = resolve_ai_endpoint('', endpoint)
    try:
        https_endpoint(target_endpoint)
        if stored_endpoint is not None:
            validate_key_target(stored_endpoint, target_endpoint)
    except ValueError as e:
        return JsonResponse({'error': str(e)}, status=400)

    payload = {
        'model': model_id,
        'max_tokens': 1,
        'messages': [{'role': 'user', 'content': 'ping'}],
    }
    req = urllib.request.Request(
        target_endpoint,
        data=json.dumps(payload).encode('utf-8'),
        headers=build_ai_headers(api_key),
        method='POST',
    )
    try:
        with observe_api_call(ApiCallEvent.Source.PROBE, f'激励测试:{model_id}'[:100], account_id=request.user.pk) as set_http_status:
            opener = build_opener(ProxyHandler({}), PublicHTTPSHandler(), NoRedirects())
            with opener.open(req, timeout=15) as resp:
                set_http_status(resp)
                raw = resp.read(5 * 1024 * 1024 + 1)
            _ai_first_choice(_ai_parse_json_body(raw))
        return JsonResponse({'success': True, 'message': '连接成功，API Key 有效！'})
    except HTTPError as e:
        body = e.read(4096).decode('utf-8', 'ignore')
        return JsonResponse({'error': f'连接失败 (HTTP {e.code}): {body[:200]}'}, status=502)
    except Exception as e:
        return JsonResponse({'error': f'连接失败: {e}'}, status=502)

