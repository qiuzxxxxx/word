"""学习成就系统服务

提供成就检查、解锁、查询等功能。
"""

import logging
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Count, Q, Subquery, Sum
from django.utils import timezone

from accounts.workspaces import learning_db

logger = logging.getLogger(__name__)


# 预定义的成就（可通过 admin 或 data migration 创建）
DEFAULT_ACHIEVEMENTS = [
    # 连续打卡系列
    {'key': 'streak_3', 'name': '三日坚持', 'description': '连续打卡 3 天', 'icon': 'ph-fire',
     'category': 'streak', 'threshold': 3, 'condition_type': 'streak_days', 'sort_order': 1},
    {'key': 'streak_7', 'name': '一周达人', 'description': '连续打卡 7 天', 'icon': 'ph-fire',
     'category': 'streak', 'threshold': 7, 'condition_type': 'streak_days', 'sort_order': 2},
    {'key': 'streak_30', 'name': '月度之星', 'description': '连续打卡 30 天', 'icon': 'ph-trophy',
     'category': 'streak', 'threshold': 30, 'condition_type': 'streak_days', 'sort_order': 3},
    {'key': 'streak_100', 'name': '百日精进', 'description': '连续打卡 100 天', 'icon': 'ph-crown',
     'category': 'streak', 'threshold': 100, 'condition_type': 'streak_days', 'sort_order': 4},
    
    # 单词数量系列
    {'key': 'words_100', 'name': '初窥门径', 'description': '掌握 100 个单词', 'icon': 'ph-book-open',
     'category': 'words', 'threshold': 100, 'condition_type': 'words_mastered', 'sort_order': 10},
    {'key': 'words_500', 'name': '学有所成', 'description': '掌握 500 个单词', 'icon': 'ph-book-open',
     'category': 'words', 'threshold': 500, 'condition_type': 'words_mastered', 'sort_order': 11},
    {'key': 'words_1000', 'name': '词汇达人', 'description': '掌握 1000 个单词', 'icon': 'ph-star',
     'category': 'words', 'threshold': 1000, 'condition_type': 'words_mastered', 'sort_order': 12},
    {'key': 'words_2000', 'name': '考研必备', 'description': '掌握 2000 个单词', 'icon': 'ph-graduation-cap',
     'category': 'words', 'threshold': 2000, 'condition_type': 'words_mastered', 'sort_order': 13},
    
    # 正确率系列
    {'key': 'accuracy_80', 'name': '准确射手', 'description': '最近 24 小时答满 20 次，正确率达到 80%', 'icon': 'ph-target',
     'category': 'accuracy', 'threshold': 80, 'condition_type': 'accuracy_percent', 'sort_order': 20},
    {'key': 'accuracy_90', 'name': '神准无比', 'description': '最近 24 小时答满 20 次，正确率达到 90%', 'icon': 'ph-target',
     'category': 'accuracy', 'threshold': 90, 'condition_type': 'accuracy_percent', 'sort_order': 21},
    {'key': 'accuracy_100', 'name': '完美无瑕', 'description': '最近 24 小时至少作答 20 次，全部答对', 'icon': 'ph-diamond',
     'category': 'accuracy', 'threshold': 100, 'condition_type': 'accuracy_perfect', 'sort_order': 22},
    
    # 学习时长系列
    {'key': 'time_60', 'name': '初学时', 'description': '累计学习 60 分钟', 'icon': 'ph-lightning',
     'category': 'time', 'threshold': 60, 'condition_type': 'study_minutes', 'sort_order': 30},
    {'key': 'time_300', 'name': '勤学不辍', 'description': '累计学习 5 小时', 'icon': 'ph-lightning',
     'category': 'time', 'threshold': 300, 'condition_type': 'study_minutes', 'sort_order': 31},
    {'key': 'time_600', 'name': '学海无涯', 'description': '累计学习 10 小时', 'icon': 'ph-medal',
     'category': 'time', 'threshold': 600, 'condition_type': 'study_minutes', 'sort_order': 32},
]

BADGE_ART = {
    'streak_3': (0, '三天里，你一次次回到书桌。坚持就是这样开始的。'),
    'streak_7': (1, '整整一周，你给学习留出了位置。记住这个适合自己的节奏。'),
    'streak_30': (2, '三十天的积累很扎实。现在可以停一停，看看自己走了多远。'),
    'streak_100': (3, '一百次回到书桌，都是你为自己做出的选择。'),
    'words_100': (4, '你已经掌握了一百词。下次读文章时，留意和它们重逢的时刻。'),
    'words_500': (5, '五百个词里，曾经看不懂的那些，现在也能慢慢认出来了。'),
    'words_1000': (6, '一千个词，来自你每次愿意再想一想、再写一遍。'),
    'words_2000': (7, '两千个词已经积累下来，你可以带着它们去读更长的文章。'),
    'accuracy_80': (8, '多数答案已经能自己想出来了。剩下的几题，正好告诉你接下来可以练什么。'),
    'accuracy_90': (9, '你对这些词越来越有把握。换个语境试试，也许会有新的发现。'),
    'accuracy_100': (10, '这一轮的每次作答都对了。值得为自己高兴一下。'),
    'time_60': (11, '你已经为学习留出了一个小时。慢慢来，这些时间会一点点积累起来。'),
    'time_300': (12, '五个小时，来自许多次踏实的练习。也记得给自己留出休息时间。'),
    'time_600': (13, '十个小时的专注已经留在记录里。按适合自己的节奏继续就好。'),
}

ANSWER_ACTIONS = ('known', 'unknown', 'spelling_ok', 'spelling_wrong', 'meaning_ok', 'meaning_wrong')
CORRECT_ACTIONS = ('known', 'spelling_ok', 'meaning_ok')


def badge_identity(key, name, icon):
    art, _ = BADGE_ART.get(key, (None, ''))
    return {'key': key, 'name': name, 'icon': icon, 'art': art}


def describe_achievement(badge, award=None):
    unlocked_at = award.unlocked_at if award else None
    return {
        **badge_identity(badge.key, badge.name, badge.icon),
        'description': badge.description, 'category': badge.category, 'threshold': badge.threshold,
        'quote': BADGE_ART.get(badge.key, (None, '这一步已经走到了。按自己的节奏继续吧。'))[1],
        'unlocked': award is not None,
        'unlocked_at': unlocked_at.isoformat() if unlocked_at else None,
        'unlocked_label': timezone.localtime(unlocked_at).strftime('%Y-%m-%d %H:%M') if unlocked_at else None,
    }


def get_worn_achievement(user_id, *, using=None):
    from .models import UserAchievement, UserSettings

    using = using or learning_db()
    worn_key = UserSettings.objects.using(using).order_by('pk').values('worn_achievement_key')[:1]
    return (UserAchievement.objects.using(using).select_related('achievement')
            .filter(user_id=user_id, achievement__is_active=True, achievement__key=Subquery(worn_key)).first())

def init_default_achievements():
    """初始化默认成就（幂等操作）"""
    from words.models import Achievement
    created_count = 0
    for data in DEFAULT_ACHIEVEMENTS:
        _, created = Achievement.objects.update_or_create(
            key=data['key'],
            defaults=data
        )
        if created:
            created_count += 1
    return created_count


def check_and_unlock_achievements(user_id, conditions=None, *, historical=False):
    from words.models import Achievement, UserAchievement

    with transaction.atomic(using=learning_db()):
        unlocked_ids = UserAchievement.objects.filter(user_id=user_id).order_by().values('achievement_id')
        candidates = Achievement.objects.filter(is_active=True).exclude(pk__in=unlocked_ids)
        if conditions is not None:
            candidates = candidates.filter(condition_type__in=conditions)
        candidates = list(candidates)
        if not candidates:
            return False
        stats = _calculate_user_stats({badge.condition_type for badge in candidates}, historical)
        unlocked = False
        for badge in candidates:
            if _check_achievement_condition(badge, stats):
                _, created = UserAchievement.objects.get_or_create(user_id=user_id, achievement_id=badge.pk)
                unlocked |= created
        return unlocked


def _calculate_user_stats(conditions, historical):
    from words.models import StudyProgress, DailyCheckIn, StudyRecord

    stats = {}
    if 'streak_days' in conditions:
        stats['streak_days'] = _calculate_streak(historical)
    if 'words_mastered' in conditions:
        stats['words_mastered'] = StudyProgress.objects.filter(status='mastered').count()
    if 'study_minutes' in conditions:
        stats['study_minutes'] = DailyCheckIn.objects.aggregate(seconds=Sum('study_duration', default=0))['seconds'] // 60
    if {'accuracy_percent', 'accuracy_perfect'} & conditions:
        recent = StudyRecord.objects.filter(
            created_at__gte=timezone.now() - timedelta(hours=24), action__in=ANSWER_ACTIONS,
        ).aggregate(total=Count('pk'), correct=Count('pk', filter=Q(action__in=CORRECT_ACTIONS)))
        total, correct = recent['total'], recent['correct']
        stats['accuracy_percent'] = correct * 100 / total if total >= 20 else 0
        stats['accuracy_perfect'] = total >= 20 and correct == total
    return stats


def _calculate_streak(historical):
    from words.models import DailyCheckIn

    dates = DailyCheckIn.objects.filter(is_checked=True, date__lte=timezone.localdate())
    expected = timezone.localdate()
    longest = streak = 0
    for date in dates.order_by('-date').values_list('date', flat=True).iterator():
        if date != expected and not historical:
            break
        streak = streak + 1 if date == expected else 1
        longest = max(longest, streak)
        expected = date - timedelta(days=1)
    return longest


def _check_achievement_condition(achievement, stats):
    """检查成就是否满足解锁条件"""
    condition = achievement.condition_type
    threshold = achievement.threshold
    
    if condition == 'streak_days':
        return stats.get('streak_days', 0) >= threshold
    elif condition == 'words_mastered':
        return stats.get('words_mastered', 0) >= threshold
    elif condition == 'study_minutes':
        return stats.get('study_minutes', 0) >= threshold
    elif condition == 'accuracy_percent':
        return stats.get('accuracy_percent', 0) >= threshold
    elif condition == 'accuracy_perfect':
        return stats.get('accuracy_perfect', False)
    
    return False


def award_after(view, *conditions):
    @wraps(view)
    def award(request, *args, **kwargs):
        response = view(request, *args, **kwargs)
        if (request.method == 'POST' and getattr(settings, 'SERVER_MODE', False)
                and request.user.is_authenticated and 200 <= response.status_code < 300):
            try:
                if check_and_unlock_achievements(request.user.pk, conditions):
                    response['X-Vocab-Achievements'] = '1'
            except DatabaseError:
                logger.exception('Could not record learning achievements')
        return response

    return award
