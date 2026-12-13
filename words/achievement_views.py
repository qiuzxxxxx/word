import json

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from accounts.workspaces import learning_db

from .achievements import check_and_unlock_achievements, describe_achievement
from .models import Achievement, UserAchievement, UserSettings


def _achievement_payload(awards):
    unlocked = list(awards.select_related('achievement').order_by('-unlocked_at', '-pk'))
    recent = [describe_achievement(entry.achievement, entry) for entry in unlocked]
    badges = list(Achievement.objects.filter(is_active=True))
    unlocked_by_id = {entry.achievement_id: entry for entry in unlocked}
    badges.sort(key=lambda badge: badge.pk not in unlocked_by_id)
    worn_key = UserSettings.objects.values_list('worn_achievement_key', flat=True).first()
    return JsonResponse({
        'success': True, 'unlocked_count': len(unlocked), 'total_count': len(badges),
        'recent': recent[:5], 'all': [describe_achievement(badge, unlocked_by_id.get(badge.pk)) for badge in badges],
        'pending': [data for entry, data in zip(unlocked, recent) if entry.celebrated_at is None],
        'worn': next((data for data in recent if data['key'] == worn_key), None),
    })


@never_cache
@require_http_methods(['GET', 'POST'])
def api_achievements(request):
    if request.user.is_authenticated:
        user_id = request.user.pk
    elif getattr(settings, 'SERVER_MODE', False):
        return JsonResponse({'error': '请先登录'}, status=401)
    else:
        user, _ = get_user_model().objects.using(learning_db()).get_or_create(
            id=1, defaults={'username': 'local_user', 'is_active': False},
        )
        user_id = user.pk

    awards = UserAchievement.objects.filter(user_id=user_id, achievement__is_active=True)
    if request.method == 'GET':
        if request.GET.get('scope') == 'pending':
            pending = awards.filter(celebrated_at__isnull=True).select_related('achievement').order_by('-unlocked_at', '-pk')
            return JsonResponse({'success': True, 'pending': [describe_achievement(row.achievement, row) for row in pending]})
        return _achievement_payload(awards)

    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': '成就操作格式有误'}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({'error': '成就操作格式有误'}, status=400)
    if data.get('action') == 'check':
        request.workspace_unchanged = not check_and_unlock_achievements(user_id, historical=True)
        return _achievement_payload(awards)
    if data.get('action') != 'update':
        return JsonResponse({'error': '未知的成就操作'}, status=400)

    seen = data.get('seen', [])
    wear = data.get('wear', '')
    if (not isinstance(seen, list) or len(seen) > 100 or any(not isinstance(key, str) or len(key) > 50 for key in seen)
            or not isinstance(wear, str) or len(wear) > 50):
        return JsonResponse({'error': '成就操作格式有误'}, status=400)

    with transaction.atomic(using=learning_db()):
        if 'wear' in data:
            if wear and not awards.filter(achievement__key=wear).exists():
                return JsonResponse({'error': '请先解锁这枚勋章'}, status=400)
            pref = UserSettings.get_settings()
            if pref.worn_achievement_key != wear:
                UserSettings.objects.filter(pk=pref.pk).update(worn_achievement_key=wear)
                if getattr(settings, 'SERVER_MODE', False):
                    from accounts.models import Account

                    Account.objects.filter(pk=user_id).update(worn_achievement_revision=F('worn_achievement_revision') + 1)
        if seen:
            awards.filter(celebrated_at__isnull=True, achievement__key__in=seen).update(celebrated_at=timezone.now())
    request.workspace_unchanged = True
    return _achievement_payload(awards)
