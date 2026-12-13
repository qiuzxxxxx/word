import re
import unicodedata
from hashlib import sha256
from heapq import nsmallest
from random import Random
from urllib.parse import urlencode
from uuid import UUID, uuid4

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.db.models import Count, Max, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_http_methods

from accounts.workspaces import learning_db

from .models import Word, WordSenseAttempt


ROUND_SIZE = 10
ROUND_SALT = 'words.sense-review'
SENSE_LABELS = ('需巩固', '未测', '巩固中', '已掌握')


def _normalize(text):
    return ' '.join(unicodedata.normalize('NFKC', text).split()).casefold()


def _senses(word):
    grouped = word.get_meanings_by_pos()
    entries = [
        ('' if pos == '未分类' else pos, value)
        for pos, meanings in grouped.items() if isinstance(meanings, list)
        for value in meanings if isinstance(value, str) and value.strip()
    ]
    result = {}
    covered = set()
    for pos, value in entries:
        for meaning in re.split(r'[；;]', value):
            meaning = meaning.strip()
            if meaning:
                normalized = _normalize(meaning)
                key = _sense_key(pos, normalized)
                result[key] = {'key': key, 'pos': pos, 'meaning': meaning}
                covered.add(normalized)
    for meanings in (word.get_meanings(), word.get_uncommon_meanings()):
        if not isinstance(meanings, list):
            continue
        for value in meanings:
            if not isinstance(value, str):
                continue
            for meaning in re.split(r'[；;]', value):
                meaning = meaning.strip()
                normalized = _normalize(meaning)
                if normalized and normalized not in covered:
                    key = _sense_key('', normalized)
                    result[key] = {'key': key, 'pos': '', 'meaning': meaning}
                    covered.add(normalized)
    return result


def _sense_key(pos, normalized_meaning):
    return sha256(f'{_normalize(pos)}\0{normalized_meaning}'.encode()).hexdigest()[:32]


def _results(query):
    return {(row['word_id'], row['sense_key']): row for row in query.order_by().values('word_id', 'sense_key').annotate(
        total=Count('pk'), passed=Count('pk', filter=Q(correct=True)),
        last_right=Max('answered_at', filter=Q(correct=True)),
        last_wrong=Max('answered_at', filter=Q(correct=False)),
    )}


def _priority(result):
    if not result:
        return (1, 0)
    right, wrong = result['last_right'], result['last_wrong']
    if wrong and (right is None or wrong >= right):
        return (0, wrong.timestamp())
    passed = result['passed']
    return (3 if passed >= 2 and 3 * passed >= 2 * result['total'] else 2, right.timestamp())


def describe_senses(word):
    results = _results(WordSenseAttempt.objects.filter(word=word))
    details = []
    for key, sense in _senses(word).items():
        result = results.get((word.pk, key))
        details.append({**sense, 'label': SENSE_LABELS[_priority(result)[0]],
                        'total': result['total'] if result else 0, 'passed': result['passed'] if result else 0})
    return details


def _choose_senses(target):
    if target:
        results = _results(WordSenseAttempt.objects.filter(word=target))
        words = [target]
    else:
        results = _results(WordSenseAttempt.objects.all())
        words = (Word.objects.filter(progress__is_excluded=False).exclude(progress__status='new')
                 .only('pk', 'word', 'meanings_by_pos', 'meanings', 'uncommon_meanings')
                 .order_by('pk').iterator(chunk_size=500))

    def candidates():
        for word in words:
            senses = _senses(word)
            if senses and re.search(r'[a-zA-Z0-9]', word.word):
                key = min(senses, key=lambda sense_key: _priority(results.get((word.pk, sense_key))))
                yield word.pk, key

    return nsmallest(1 if target else ROUND_SIZE, candidates(), key=lambda key: _priority(results.get(key)))


def _context_sentence(word, sense, senses):
    translation = _normalize(word.example_zh)
    if not translation or not word.example_en:
        return ''
    matches = set()
    for key, candidate in senses.items():
        if any(len(alias) >= 2 and alias in translation for alias in _aliases(candidate['meaning'])):
            matches.add(key)
    if matches != {sense['key']}:
        return ''
    sentence, count = re.subn(r'(?<!\w)' + re.escape(word.word) + r'(?!\w)', '____', word.example_en, flags=re.I)
    return sentence if count else ''


def _aliases(meaning):
    return {_normalize(part) for part in re.split(r'[，,、]', meaning) if part.strip()}


def _choices(word, question, seed):
    aliases = _aliases(question['meaning'])
    vocabulary = Word.objects.only('pk', 'word', 'meanings', 'meanings_by_pos', 'uncommon_meanings')
    nearby = list(vocabulary.filter(pk__gt=word.pk).order_by('pk')[:16])
    nearby.extend(vocabulary.filter(pk__lt=word.pk).order_by('-pk')[:16])
    randomizer = Random(seed)
    randomizer.shuffle(nearby)
    choices = [word.word]
    for candidate in nearby:
        senses = _senses(candidate)
        if not senses or any(aliases & _aliases(item['meaning']) for item in senses.values()):
            continue
        choices.append(candidate.word)
        if len(choices) == 4:
            break
    randomizer.shuffle(choices)
    return choices if len(choices) >= 3 else []


@require_http_methods(['GET', 'POST'])
def sense_review(request):
    if not getattr(settings, 'SERVER_MODE', False):
        raise Http404
    entry_url = reverse('words:sense_review')
    token = request.GET.get('round', '')
    if not token:
        if request.method == 'POST':
            raise Http404
        word_id = request.GET.get('word', '')
        if word_id and (not word_id.isascii() or not word_id.isdigit() or len(word_id) > 18):
            raise Http404
        target = get_object_or_404(Word, pk=word_id) if word_id else None
        queue = _choose_senses(target)
        if not queue:
            return render(request, 'sense_review.html', {'empty': True, 'target': target})
        token = signing.dumps([request.user.pk, uuid4().hex, queue, word_id], salt=ROUND_SALT, compress=True)
        return redirect(entry_url + '?' + urlencode({'round': token}))

    try:
        owner, round_hex, queue, word_id = signing.loads(token, salt=ROUND_SALT, max_age=86400)
    except signing.BadSignature:
        return render(request, 'sense_review.html', {'expired': True}, status=400)
    if owner != request.user.pk:
        raise Http404

    round_id = UUID(hex=round_hex)
    round_url = entry_url + '?' + urlencode({'round': token})
    restart_url = entry_url + ('?' + urlencode({'word': word_id}) if word_id else '')
    attempts = {attempt.position: attempt for attempt in WordSenseAttempt.objects.filter(round_id=round_id)
                .select_related('word')}
    words = Word.objects.in_bulk({item[0] for item in queue if item[0]})
    if request.method == 'GET':
        feedback = request.GET.get('feedback', '')
        if feedback.isascii() and feedback.isdigit() and len(feedback) <= 2:
            attempt = attempts.get(int(feedback))
            if attempt and not attempt.correct:
                return render(request, 'sense_review.html', {'wrong': attempt.word, 'next_url': round_url})

    question = None
    for position, (word_pk, key) in enumerate(queue):
        word = words.get(word_pk)
        if position not in attempts and word:
            senses = _senses(word)
            if key in senses:
                question = senses[key]
                break

    if question is None:
        return render(request, 'sense_review.html', {'completed': True, 'total': len(attempts),
                      'passed': sum(attempt.correct for attempt in attempts.values()), 'restart_url': restart_url})

    error = ''
    if request.method == 'POST':
        if request.POST.get('position') != str(position):
            return redirect(round_url)
        from .views import _normalize_spelling

        answer = request.POST.get('answer', '').strip()
        spelling = _normalize_spelling(answer)
        if not spelling or len(answer) > 200:
            error = '请输入英文单词。'
        else:
            from accounts.auth import lock_current_account

            with transaction.atomic():
                lock_current_account(request)
                with transaction.atomic(using=learning_db()):
                    attempt, _ = WordSenseAttempt.objects.get_or_create(round_id=round_id, position=position, defaults={
                        'word': word, 'sense_key': key, 'correct': spelling == _normalize_spelling(word.word),
                    })
            return redirect(round_url if attempt.correct else round_url + '&' + urlencode({'feedback': position}))

    sentence = _context_sentence(word, question, senses)
    return render(request, 'sense_review.html', {
        'question': question, 'sentence': sentence, 'position': position,
        'choices': [] if sentence else _choices(word, question, f'{round_hex}:{position}'),
        'initial': word.word[:1], 'number': position + 1, 'round_size': len(queue),
        'round_url': round_url, 'error': error,
    })


def export_sense_attempts():
    return [{'word': row.word.word, 'sense_key': row.sense_key, 'round_id': str(row.round_id),
             'position': row.position, 'correct': row.correct, 'answered_at': row.answered_at.isoformat()}
            for row in WordSenseAttempt.objects.select_related('word').order_by('pk')]


def restore_sense_attempts(rows, word_ids):
    if not isinstance(rows, list):
        raise ValueError('词义专项备份格式有误')
    attempts = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('词义专项备份格式有误')
        if not isinstance(row.get('word'), str) or row['word'] not in word_ids:
            continue
        key, round_id, position, correct, answered = (row.get(field) for field in
                                                       ('sense_key', 'round_id', 'position', 'correct', 'answered_at'))
        if (not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{32}', key) or not isinstance(round_id, str)
                or type(position) is not int or not 0 <= position < ROUND_SIZE or type(correct) is not bool
                or not isinstance(answered, str)):
            raise ValueError('词义专项备份格式有误')
        answered_at = parse_datetime(answered)
        if answered_at is None or timezone.is_naive(answered_at) or answered_at > timezone.now():
            raise ValueError('词义专项练习时间无效')
        attempts.append(WordSenseAttempt(word_id=word_ids[row['word']], sense_key=key, round_id=UUID(round_id),
                                         position=position, correct=correct, answered_at=answered_at))
    WordSenseAttempt.objects.all().delete()
    WordSenseAttempt.objects.bulk_create(attempts)
