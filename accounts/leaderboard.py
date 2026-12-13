import logging
import sqlite3
from contextlib import closing
from datetime import datetime, time, timedelta, timezone as datetime_timezone

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.db.models import Sum
from django.http import HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from words.achievements import badge_identity, get_worn_achievement
from words.models import Achievement, DailyCheckIn, StudyProgress, StudyRecord, UserAchievement, UserSettings

from .auth import is_owner, lock_current_account
from .models import Account, AccountAvatar, SiteState
from .workspaces import workspace_path


logger = logging.getLogger(__name__)
LEADERBOARD_LIMIT = 50


def workspace_study_stats(account, start, end, *, include_details=False, exclude_imported=False):
    first_day, end_day = start.date(), end.date()
    # The owner's learning tables live in the default database.
    if is_owner(account.user):
        records = StudyRecord.objects.using('default').filter(created_at__gte=start, created_at__lt=end).exclude(action='skip')
        if exclude_imported:
            records = records.filter(is_imported=False)
        score = records.order_by().values('word_id').distinct().count()
        if not include_details:
            return score, None, None
        seconds = DailyCheckIn.objects.using('default').filter(date__gte=first_day, date__lt=end_day).aggregate(
            total=Sum('study_duration', default=0),
        )['total']
        new_words = StudyProgress.objects.using('default').filter(
            learned_date__gte=first_day, learned_date__lt=end_day,
        ).exclude(status='new').count()
        return score, max(0, seconds), new_words

    path = workspace_path(account.pk)
    if not path.is_file():
        return (0, 0, 0) if include_details else (0, None, None)
    # Use an independent read-only connection so the viewer's workspace stays selected.
    # Django stores these SQLite DateTimeFields as naive UTC timestamps.
    bounds = [
        value.astimezone(datetime_timezone.utc).replace(tzinfo=None).isoformat(sep=' ')
        for value in (start, end)
    ]
    with closing(sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True, timeout=1)) as connection:
        score, = connection.execute(
            f'SELECT COUNT(DISTINCT word_id) FROM {StudyRecord._meta.db_table} '
            'WHERE created_at >= ? AND created_at < ? AND action <> ? AND (? = 0 OR is_imported = 0)',
            (*bounds, 'skip', int(exclude_imported)),
        ).fetchone()
        if not include_details:
            return score, None, None
        dates = (first_day.isoformat(), end_day.isoformat())
        seconds, new_words = connection.execute(
            f'SELECT (SELECT COALESCE(SUM(study_duration), 0) FROM {DailyCheckIn._meta.db_table} '
            'WHERE date >= ? AND date < ?), '
            f'(SELECT COUNT(*) FROM {StudyProgress._meta.db_table} '
            'WHERE learned_date >= ? AND learned_date < ? AND status <> ?)',
            (*dates, *dates, 'new'),
        ).fetchone()
        return score, max(0, seconds), new_words


def format_study_time(seconds):
    if seconds is None:
        return '—'
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f'{hours} 小时 {minutes:02d} 分'
    return f'{minutes} 分钟' if minutes or not seconds else f'{seconds} 秒'


def participating_accounts():
    return Account.objects.filter(leaderboard_opt_in=True, deleted_at__isnull=True, user__is_active=True)


def _leaderboard_badge(account):
    if is_owner(account.user):
        award = get_worn_achievement(account.pk, using='default')
        if award:
            badge = award.achievement
            return badge_identity(badge.key, badge.name, badge.icon)
        return None

    path = workspace_path(account.pk)
    try:
        with closing(sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True, timeout=1)) as connection:
            row = connection.execute(
                'SELECT badge.key, badge.name, badge.icon '
                f'FROM {Achievement._meta.db_table} AS badge '
                f'JOIN {UserAchievement._meta.db_table} AS award ON award.achievement_id = badge.id '
                f'WHERE badge.key = (SELECT worn_achievement_key FROM {UserSettings._meta.db_table} ORDER BY id LIMIT 1) '
                'AND badge.is_active = 1 AND award.user_id = ?',
                (account.pk,),
            ).fetchone()
    except sqlite3.Error:
        logger.debug('Could not read the worn achievement for account %s', account.pk)
        return None
    return badge_identity(*row) if row else None


def _rankings(today, first_day, viewer_id, *, include_badges=False):
    zone = timezone.get_default_timezone()
    start = datetime.combine(first_day, time.min, tzinfo=zone)
    end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=zone)
    participants = participating_accounts().select_related('user').only(
        'user__username', 'user__is_superuser', 'leaderboard_share_details', 'worn_achievement_revision',
    )
    entries = {
        f'leaderboard:v4:{start.date()}:{end.date()}:{account.pk}:{int(account.leaderboard_share_details)}': account
        for account in participants
    }
    scores = cache.get_many(entries)
    updates = {
        key: workspace_study_stats(account, start, end, include_details=account.leaderboard_share_details,
                                   exclude_imported=True)
        for key, account in entries.items()
        if key not in scores
    }
    if updates:
        cache.set_many(updates, timeout=30)
        scores.update(updates)

    ordered = sorted(
        ((account, scores[key]) for key, account in entries.items() if scores[key][0] > 0),
        key=lambda entry: (-entry[1][0], entry[0].user.username.casefold(), entry[0].pk),
    )
    rows = []
    own_row = None
    badge_rows = {}
    rank = previous_score = 0
    for position, (account, (score, seconds, new_words)) in enumerate(ordered, start=1):
        if score != previous_score:
            rank = position
            previous_score = score
        row = {
            'rank': rank, 'account_id': account.pk, 'username': account.user.username,
            'score': score, 'is_self': account.pk == viewer_id,
            'study_seconds': seconds, 'study_time': format_study_time(seconds), 'new_words': new_words,
        }
        if include_badges and (position <= LEADERBOARD_LIMIT or row['is_self']):
            badge_rows[f'leaderboard:badge:{account.pk}:{account.worn_achievement_revision}'] = (row, account)
        if row['is_self']:
            own_row = row
            if include_badges and position > LEADERBOARD_LIMIT:
                own_row['outside_visible_rows'] = True
        if position <= LEADERBOARD_LIMIT:
            rows.append(row)
    if badge_rows:
        badges = cache.get_many(badge_rows)
        new_badges = {key: _leaderboard_badge(account) for key, (_, account) in badge_rows.items() if key not in badges}
        if new_badges:
            cache.set_many(new_badges, timeout=60)
            badges.update(new_badges)
        for key, (row, _) in badge_rows.items():
            row['worn_achievement'] = badges[key]
    avatars = dict(AccountAvatar.objects.filter(
        account_id__in=[row['account_id'] for row in rows],
    ).values_list('account_id', 'version'))
    for row in rows:
        row['avatar_version'] = avatars.get(row['account_id'])
    return rows, own_row, len(ordered)


@login_required
@require_http_methods(['GET', 'POST'])
def leaderboard(request):
    period = 'today' if request.GET.get('period') == 'today' else 'week'
    site = request.site_state
    enabled = bool(site and site.leaderboard_enabled)
    if request.method == 'POST':
        action = request.POST.get('action')
        if action not in {'join', 'leave', 'share_details', 'hide_details'}:
            return HttpResponseBadRequest('无效的排行榜操作。')
        with transaction.atomic():
            account = lock_current_account(request)
            if action in {'join', 'share_details'} and not SiteState.objects.filter(pk=1, leaderboard_enabled=True).exists():
                messages.info(request, '排行榜目前已关闭。')
            else:
                if action in {'join', 'leave'}:
                    account.leaderboard_opt_in = action == 'join'
                account.leaderboard_share_details = (
                    account.leaderboard_opt_in and action in {'join', 'share_details'}
                )
                account.save(update_fields=['leaderboard_opt_in', 'leaderboard_share_details'])
                messages.success(request, {
                    'join': '已加入排行榜。',
                    'leave': '已退出排行榜。',
                    'share_details': '已更新学习时长与新学词数的展示设置。',
                    'hide_details': '已隐藏学习时长与新学词数。',
                }[action])
        return redirect(f"{reverse('leaderboard')}?period={period}")

    today = timezone.localdate()
    first_day = today if period == 'today' else today - timedelta(days=today.weekday())
    context = {
        'enabled': enabled,
        'joined': request.login_account.leaderboard_opt_in,
        'shares_details': request.login_account.leaderboard_share_details,
        'period': period,
        'first_day': first_day,
        'today': today,
        'limit': LEADERBOARD_LIMIT,
    }
    status = 200
    if enabled:
        try:
            context['rows'], context['own_row'], context['ranked_count'] = _rankings(
                today, first_day, request.user.pk, include_badges=True,
            )
        except (sqlite3.Error, DatabaseError):
            logger.exception('Could not calculate the study leaderboard')
            context['ranking_error'] = True
            status = 503
    return render(request, 'leaderboard.html', context, status=status)
