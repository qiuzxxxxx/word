"""按当前词库掌握比例计算的明代宗室主题背诵等级。"""

# 宗室称号取自《皇明祖训·职制》，另设皇帝为学习最高称号。
# 按晋级门槛升序保存，首页等级表按称号从高到低展示。
RECITATION_LEVELS = (
    {'threshold': 0, 'name': '奉国中尉', 'basis': '郡王六世孙及其后代世授此称号。'},
    {'threshold': 3, 'name': '辅国中尉', 'basis': '授予郡王的五世孙。'},
    {'threshold': 12, 'name': '镇国中尉', 'basis': '授予郡王的玄孙。'},
    {'threshold': 27, 'name': '奉国将军', 'basis': '授予郡王的曾孙。'},
    {'threshold': 47, 'name': '辅国将军', 'basis': '授予郡王的孙子。'},
    {'threshold': 59, 'name': '镇国将军', 'basis': '授予郡王诸子中未承袭王爵者。'},
    {'threshold': 72, 'name': '郡王', 'basis': '亲王的次嫡子及庶子年满十岁可受封郡王。'},
    {'threshold': 86, 'name': '亲王', 'basis': '亲王受封时，朝廷颁给金册、金宝。'},
    {'threshold': 96, 'name': '皇帝', 'basis': '明朝君主。本系统将皇帝设为最高背诵称号。'},
)


def _mastered_percent(mastered_count, total_words):
    if total_words <= 0:
        return 0.0
    return min(100.0, max(0.0, mastered_count * 100 / total_words))


def _words_for_percent(percent, total_words):
    if total_words <= 0:
        return 0
    return min(total_words, (percent * total_words + 99) // 100)


def get_recitation_level(mastered_count, total_words=0):
    """根据当前已掌握比例返回等级、晋级进度和完整等级表。

    掌握比例来自 StudyProgress.status == 'mastered' 相对词库总量，不写回单词状态。
    """
    try:
        count = max(0, int(mastered_count or 0))
    except (TypeError, ValueError):
        count = 0
    try:
        total = max(0, int(total_words or 0))
    except (TypeError, ValueError):
        total = 0

    percent = _mastered_percent(count, total)

    current_index = 0
    for index, level in enumerate(RECITATION_LEVELS):
        if percent < level['threshold']:
            break
        current_index = index

    current = dict(RECITATION_LEVELS[current_index])
    next_level = (
        dict(RECITATION_LEVELS[current_index + 1])
        if current_index + 1 < len(RECITATION_LEVELS)
        else None
    )

    if next_level:
        span = next_level['threshold'] - current['threshold']
        progress_percent = round(
            (percent - current['threshold']) * 100 / span
        ) if span else 100
        words_to_next = max(0, _words_for_percent(next_level['threshold'], total) - count)
    else:
        progress_percent = 100
        words_to_next = 0

    levels = [
        {**level, 'is_current': index == current_index}
        for index, level in enumerate(RECITATION_LEVELS)
    ]

    return {
        'mastered_count': count,
        'total_words': total,
        'mastered_percent': round(percent, 1),
        'current': current,
        'next': next_level,
        'progress_percent': max(0, min(100, progress_percent)),
        'words_to_next': words_to_next,
        'levels': levels,
    }
