import json
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.http import require_POST


def resume_context(request, session='learn'):
    account = getattr(request, 'login_account', None)
    if not getattr(settings, 'SERVER_MODE', False):
        if not getattr(request, 'cloud_account', None):
            return None
        from .desktop_cloud import checkpoint_request
        status, payload = checkpoint_request('GET', session)
        return payload if status == 200 else None
    if account is None:
        return None
    from accounts.models import LearnResume, ReviewResume

    model = ReviewResume if session == 'review' else LearnResume
    row = model.objects.filter(account=account).first()
    return {
        'revision': str(row.revision) if row else None,
        'snapshot': row.snapshot if row else None,
        'ts': int(row.updated_at.timestamp() * 1000) if row else 0,
    }


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _validate_snapshot(snapshot, *, word_keys=False):
    if snapshot is None:
        return
    if not isinstance(snapshot, dict) or snapshot.keys() != {
        'queue', 'index', 'mode', 'checkMode', 'gateRepeats', 'gateInterleave',
        'counts', 'gateDoneIds', 'gateWrongIds', 'gateCountedAs', 'position',
    }:
        raise ValueError
    repeats = snapshot['gateRepeats']
    interleave = snapshot['gateInterleave']
    if (snapshot['mode'] not in ('sequential', 'random', 'cover_en', 'cover_zh')
            or snapshot['checkMode'] not in ('none', 'spelling', 'meaning', 'gates')
            or not _integer(repeats, 1, 10) or not _integer(interleave, 0, 5)):
        raise ValueError
    queue = snapshot['queue']
    if not isinstance(queue, list) or not 1 <= len(queue) <= 60_000:
        raise ValueError
    base_ids = set()
    seen = set()
    def valid_word_ref(value):
        if word_keys:
            return isinstance(value, str) and 0 < len(value) <= 100
        return _integer(value, 1, 2**63 - 1)

    for entry in queue:
        if (not isinstance(entry, list) or len(entry) != 2
                or not valid_word_ref(entry[0]) or not _integer(entry[1], 0, interleave)):
            raise ValueError
        word_id, appearance = entry
        if (word_id, appearance) in seen or (appearance and word_id not in base_ids):
            raise ValueError
        seen.add((word_id, appearance))
        if not appearance:
            base_ids.add(word_id)

    if not _integer(snapshot['index'], 0, len(queue) - 1):
        raise ValueError
    for key in ('gateDoneIds', 'gateWrongIds'):
        ids = snapshot[key]
        if (not isinstance(ids, list) or len(ids) > len(base_ids)
                or not all(valid_word_ref(item) and item in base_ids for item in ids)):
            raise ValueError
    counts = snapshot['counts']
    if (not isinstance(counts, dict) or counts.keys() != {'mastered', 'unknown'}
            or not all(_integer(value, 0, 2**31 - 1) for value in counts.values())):
        raise ValueError
    counted = snapshot['gateCountedAs']
    base_keys = {str(word_id) for word_id in base_ids}
    if (not isinstance(counted, dict) or not counted.keys() <= base_keys
            or any(value not in ('mastered', 'unknown', 'pending') for value in counted.values())):
        raise ValueError
    position = snapshot['position']
    if (not isinstance(position, dict) or position.keys() != {'stage', 'round', 'wrong', 'clean', 'checked'}
            or not _integer(position['stage'], 0, 2) or not _integer(position['round'], 1, repeats)
            or not _integer(position['wrong'], 0, 2**31 - 1)
            or type(position['clean']) is not bool or type(position['checked']) is not bool):
        raise ValueError


@require_POST
def api_learn_resume(request, session='learn'):
    account = getattr(request, 'login_account', None)
    if account is None and not getattr(request, 'cloud_account', None):
        return JsonResponse({'error': '请登录账号后同步学习断点'}, status=403)
    try:
        if len(request.body) > 2_000_000:
            return JsonResponse({'error': '本轮背诵队列过长'}, status=413)
        data = json.loads(request.body)
        previous = UUID(data['previous']) if data['previous'] is not None else None
        revision = UUID(data['revision'])
        snapshot = data['snapshot']
        _validate_snapshot(snapshot)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return JsonResponse({'error': '背诵进度格式有误'}, status=400)

    if not getattr(settings, 'SERVER_MODE', False):
        from .desktop_cloud import checkpoint_request
        status, response = checkpoint_request('POST', session, data)
        return JsonResponse(response, status=status)

    from accounts.models import LearnResume, ReviewResume
    from accounts.auth import lock_current_account

    model = ReviewResume if session == 'review' else LearnResume
    # The central database serializes these transactions across web workers.
    with transaction.atomic():
        account = lock_current_account(request)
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


def remap_checkpoint(snapshot, ids):
    """Translate checkpoint word IDs while retaining queue order and position."""
    if snapshot is None:
        return None
    return {
        **snapshot,
        'queue': [[ids[word_id], appearance] for word_id, appearance in snapshot['queue']],
        'gateDoneIds': [ids[word_id] for word_id in snapshot['gateDoneIds']],
        'gateWrongIds': [ids[word_id] for word_id in snapshot['gateWrongIds']],
        'gateCountedAs': {
            str(ids[word_id] if word_id in ids else ids[int(word_id)]): value
            for word_id, value in snapshot['gateCountedAs'].items()
        },
    }
