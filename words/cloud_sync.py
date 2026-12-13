"""Full-fidelity workspace snapshot export & restore for EXE <-> Web cloud sync."""

import logging
from datetime import datetime

from django.contrib.auth import get_user_model
from django.db import connections, transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from accounts.workspaces import learning_db
from words.models import (
    AICallLog, AIModel, Achievement, Cet6TranslationPassage, Cet6TranslationPractice,
    ChatMessage, Conversation, DailyArticle, DailyCheckIn, DailyPick, ExamQuestion, Favorite,
    GeneratedCet6Paper, GeneratedCet6Question, GeneratedPaper, GeneratedQuestion,
    ImportLog, KnowledgeFeedback, LearningReport, Note, PendingJudgment, PickRecord,
    PickRecordWord, PosLearningAttempt, PosLessonCache, QuickMemory, StudyPlan,
    StudyPreset, StudyProgress, StudyRecord, StudySession, TranslationFavorite,
    TranslationPractice, TranslationSentence, Unit, UserAchievement, UserSettings,
    Word, WordFamily, WordFamilyMember, WordFormationPattern, WordRelation,
    WritingPhrase, WritingPractice,
)

logger = logging.getLogger(__name__)

SYNC_SCHEMA_VERSION = 'cloud-sync-1.0'

_SETTINGS_MODEL_FIELDS = (
    'assistant_model', 'recognize_model', 'review_model', 'quick_memory_model',
    'meaning_check_model', 'exam_model', 'cet6_translation_model', 'pos_learning_model',
)


def _dt_iso(val):
    return val.isoformat() if val else None


def _date_iso(val):
    return val.isoformat() if val else None


def _parse_dt(raw):
    if not raw:
        return None
    dt = parse_datetime(str(raw))
    if dt is not None and timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_default_timezone())
    return dt


def _parse_d(raw):
    if not raw:
        return None
    return parse_date(str(raw)[:10])


def _personal_model_key(m):
    return (
        (m.provider or '').strip(),
        (m.model_id or '').strip(),
        (m.base_url or '').strip(),
        (m.endpoint or '').strip(),
    )


def _model_ref(m):
    if m is None or m.desktop_remote_ref:
        return None
    if m.shared_model_id:
        return {'kind': 'shared', 'shared_model_id': m.shared_model_id}
    if getattr(m, 'grant_id', None):
        return {'kind': 'grant', 'grant_id': m.grant_id}
    return {'kind': 'personal', 'old_id': m.id, 'key': list(_personal_model_key(m))}


def _question_key(q):
    if q is None:
        return None
    return [q.exam_type, q.year, q.question_type, q.genre or '']


def _sentence_key(s):
    if s is None:
        return None
    if s.source_type == 'past_paper' and s.question_id:
        return {'kind': 'past_paper', 'question': _question_key(s.question), 'order': s.order}
    return {'kind': 'custom', 'old_id': s.id}


def _knowledge_feedback_ref(fb):
    tt = fb.target_type
    if tt == 'word':
        w = Word.objects.filter(id=fb.target_id).values_list('word', flat=True).first()
        return {'word': w} if w else {}
    if tt == 'family':
        key = WordFamily.objects.filter(id=fb.target_id).values_list('key', flat=True).first()
        return {'key': key} if key else {}
    if tt == 'member':
        m = WordFamilyMember.objects.filter(id=fb.target_id).select_related('word', 'family').first()
        if not m:
            return {}
        return {
            'family_key': m.family.key,
            'word': m.word.word if m.word else None,
            'outside_word': m.outside_word,
            'pos': m.pos,
            'relation': m.relation,
        }
    if tt == 'pattern':
        p = WordFormationPattern.objects.filter(id=fb.target_id).select_related('family').first()
        if not p:
            return {}
        return {
            'family_key': p.family.key if p.family else None,
            'name': p.name,
            'kind': p.kind,
        }
    if tt == 'relation':
        r = WordRelation.objects.filter(id=fb.target_id).select_related('word', 'related_word', 'family').first()
        if not r:
            return {}
        return {
            'family_key': r.family.key if r.family else None,
            'word': r.word.word if r.word else None,
            'related_word': r.related_word.word if r.related_word else None,
            'outside_word': r.outside_word,
            'rel_type': r.rel_type,
        }
    return {}


def export_daily_articles():
    return [
        {
            'date': _date_iso(article.date),
            'title': article.title,
            'passage': article.passage,
            'translation': article.translation,
            'created_at': _dt_iso(article.created_at),
            'words': [word.word for word in article.words.all()],
        }
        for article in DailyArticle.objects.prefetch_related('words').order_by('date')
    ]


def restore_daily_articles(items, word_id_map):
    if not isinstance(items, list):
        raise ValueError('文章数据格式无效')
    DailyArticle.objects.all().delete()
    for item in items:
        article = DailyArticle.objects.create(
            date=_parse_d(item['date']), title=item['title'], passage=item['passage'],
            translation=item.get('translation', ''),
        )
        article.words.set([word_id_map[name] for name in item['words']])
        created_at = _parse_dt(item.get('created_at'))
        if created_at:
            DailyArticle.objects.filter(pk=article.pk).update(created_at=created_at)


def export_workspace_snapshot(*, target_user_id=None):
    """Export all learning data from the active learning_db() workspace."""
    settings_obj = UserSettings.get_settings()
    model_by_id = {m.id: m for m in AIModel.objects.all()}

    settings_data = {
        'font_size': settings_obj.font_size,
        'dark_mode': settings_obj.dark_mode,
        'theme': settings_obj.theme,
        'pronunciation_on': settings_obj.pronunciation_on,
        'auto_read': settings_obj.auto_read,
        'speech_rate': settings_obj.speech_rate,
        'voice_type': settings_obj.voice_type,
        'daily_new_target': settings_obj.daily_new_target,
        'daily_review_target': settings_obj.daily_review_target,
        'batch_size': settings_obj.batch_size,
        'gate_answer_show': settings_obj.gate_answer_show,
        'use_ai_meaning_check': settings_obj.use_ai_meaning_check,
        'model_refs': {
            field: _model_ref(model_by_id.get(getattr(settings_obj, f'{field}_id', None)))
            for field in _SETTINGS_MODEL_FIELDS
        },
    }

    word_text_by_id = dict(Word.objects.values_list('id', 'word'))
    ach_qs = UserAchievement.objects.select_related('achievement').all()
    if target_user_id is not None:
        ach_qs = ach_qs.filter(user_id=target_user_id)

    return {
        'schema': SYNC_SCHEMA_VERSION,
        'exported_at': timezone.localtime().isoformat(),
        'settings': settings_data,
        'units': [
            {
                'number': u.number,
                'name': u.name,
                'category': u.category,
                'word_count': u.word_count,
            }
            for u in Unit.objects.all()
        ],
        'words': [
            {
                'word': w.word,
                'phonetic_us': w.phonetic_us,
                'phonetic_uk': w.phonetic_uk,
                'pos': w.pos,
                'meanings': w.meanings,
                'meanings_by_pos': w.meanings_by_pos,
                'uncommon_meanings': w.uncommon_meanings,
                'collocations': w.collocations,
                'word_forms': w.word_forms,
                'example_en': w.example_en,
                'example_zh': w.example_zh,
                'category': w.category,
                'unit_number': w.unit.number,
                'list_number': w.list_number,
            }
            for w in Word.objects.select_related('unit').all()
        ],
        'progress': [
            {
                'word': p.word.word if p.word else None,
                'status': p.status,
                'mastery_level': p.mastery_level,
                'review_count': p.review_count,
                'error_count': p.error_count,
                'last_review': _dt_iso(p.last_review),
                'next_review': _date_iso(p.next_review),
                'is_today_new': p.is_today_new,
                'learned_date': _date_iso(p.learned_date),
                'uncommon_pos': p.uncommon_pos,
                'spelling_attempts': p.spelling_attempts,
                'spelling_correct': p.spelling_correct,
                'meaning_attempts': p.meaning_attempts,
                'meaning_correct': p.meaning_correct,
                'consecutive_correct': p.consecutive_correct,
                'is_excluded': p.is_excluded,
                'manual_level': p.manual_level,
                'risk_override': p.risk_override,
            }
            for p in StudyProgress.objects.select_related('word').all()
        ],
        'study_records': [
            {
                'word': r.word.word if r.word else None,
                'action': r.action,
                'source': r.source,
                'mode': r.mode,
                'is_imported': bool(r.is_imported),
                'mistake_type': r.mistake_type,
                'error_detail': r.error_detail,
                'created_at': _dt_iso(r.created_at),
            }
            for r in StudyRecord.objects.select_related('word').order_by('id')
        ],
        'study_sessions': [
            {
                'date': _date_iso(s.date),
                'mode': s.mode,
                'start_time': _dt_iso(s.start_time),
                'end_time': _dt_iso(s.end_time),
                'words_count': s.words_count,
                'correct_count': s.correct_count,
            }
            for s in StudySession.objects.order_by('id')
        ],
        'plans': [
            {
                'name': p.name,
                'daily_new_words': p.daily_new_words,
                'daily_review_count': p.daily_review_count,
                'target_date': _date_iso(p.target_date),
                'unit_range': p.unit_range,
                'is_active': p.is_active,
                'start_date': _date_iso(p.start_date),
            }
            for p in StudyPlan.objects.order_by('id')
        ],
        'checkins': [
            {
                'date': _date_iso(c.date),
                'new_words_learned': c.new_words_learned,
                'words_reviewed': c.words_reviewed,
                'study_duration': c.study_duration,
                'correct_rate': c.correct_rate,
                'today_correct': c.today_correct,
                'today_wrong': c.today_wrong,
                'is_checked': c.is_checked,
            }
            for c in DailyCheckIn.objects.order_by('date')
        ],
        'favorites': [
            {'word': f.word.word if f.word else None, 'created_at': _dt_iso(f.created_at)}
            for f in Favorite.objects.select_related('word').order_by('id')
        ],
        'notes': [
            {'word': n.word.word if n.word else None, 'content': n.content, 'page_number': n.page_number}
            for n in Note.objects.select_related('word').order_by('id')
        ],
        'quick_memories': [
            {'word': qm.word.word if qm.word else None, 'content': qm.content, 'created_at': _dt_iso(qm.created_at)}
            for qm in QuickMemory.objects.select_related('word').order_by('id')
        ],
        'daily_picks': [
            {'word': dp.word.word if dp.word else None, 'date': _date_iso(dp.date)}
            for dp in DailyPick.objects.select_related('word').order_by('id')
        ],
        'daily_articles': export_daily_articles(),
        'pick_records': [
            {
                'name': r.name,
                'created_at': _dt_iso(r.created_at),
                'words': [
                    {'word': m.word.word, 'position': m.position}
                    for m in r.words.select_related('word').order_by('position', 'id')
                    if m.word
                ],
            }
            for r in PickRecord.objects.order_by('id')
        ],
        'presets': [
            {'name': p.name, 'preset_type': p.preset_type, 'params': p.params, 'created_at': _dt_iso(p.created_at)}
            for p in StudyPreset.objects.order_by('id')
        ],
        'personal_ai_models': [
            {
                'id': m.id,
                'provider': m.provider,
                'model_id': m.model_id,
                'display_name': m.display_name,
                'base_url': m.base_url,
                'endpoint': m.endpoint,
                'context': m.context,
                'vision': m.vision,
                'enabled': m.enabled,
            }
            for m in AIModel.objects.filter(
                shared_model_id__isnull=True, grant_id__isnull=True, desktop_remote_ref__isnull=True,
            ).order_by('id')
        ],
        'shared_ai_models': [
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
        ],
        'conversations': [
            {'id': c.id, 'title': c.title, 'created_at': _dt_iso(c.created_at)}
            for c in Conversation.objects.order_by('id')
        ],
        'chat_messages': [
            {
                'role': m.role,
                'content': m.content,
                'word': word_text_by_id.get(m.word_id) if m.word_id else None,
                'conversation_id': m.conversation_id,
                'attachments': m.attachments,
                'created_at': _dt_iso(m.created_at),
            }
            for m in ChatMessage.objects.order_by('id')
        ],
        'writing_practices': [
            {
                'id': w.id,
                'question_key': _question_key(w.question),
                'mode': w.mode,
                'source': w.source,
                'user_input': w.user_input,
                'ai_output': w.ai_output,
                'score_json': w.score_json,
                'feedback': w.feedback,
                'created_at': _dt_iso(w.created_at),
            }
            for w in WritingPractice.objects.select_related('question').order_by('id')
        ],
        'writing_phrases': [
            {
                'practice_id': p.practice_id,
                'phrase': p.phrase,
                'meaning': p.meaning,
                'phrase_type': p.phrase_type,
                'is_collected': p.is_collected,
                'created_at': _dt_iso(p.created_at),
            }
            for p in WritingPhrase.objects.order_by('id')
        ],
        'custom_translation_sentences': [
            {
                'id': s.id,
                'question_key': _question_key(s.question),
                'order': s.order,
                'sentence_en': s.sentence_en,
                'sentence_zh': s.sentence_zh,
                'difficulty': s.difficulty,
                'syntax_tags': s.syntax_tags,
                'source_type': s.source_type,
                'source_note': s.source_note,
                'verified': s.verified,
            }
            for s in TranslationSentence.objects.exclude(source_type='past_paper').select_related('question').order_by('id')
        ],
        'generated_papers': [
            {
                'title': gp.title,
                'mode': gp.mode,
                'source': gp.source,
                'config_json': gp.config_json,
                'target_words': [word_text_by_id[wid] for wid in (gp.target_word_ids or []) if wid in word_text_by_id],
                'syntax_tags': gp.syntax_tags,
                'difficulty': gp.difficulty,
                'status': gp.status,
                'error_message': gp.error_message,
                'retry_count': gp.retry_count,
                'model_id': gp.model_id,
                'prompt_hash': gp.prompt_hash,
                'raw_response': gp.raw_response,
                'duration_ms': gp.duration_ms,
                'created_at': _dt_iso(gp.created_at),
                'questions': [
                    {
                        'sentence_id': gq.sentence_id,
                        'order': gq.order,
                        'syntax_tree_json': gq.syntax_tree_json,
                        'target_words': [word_text_by_id[wid] for wid in (gq.target_word_ids or []) if wid in word_text_by_id],
                        'difficulty': gq.difficulty,
                        'difficulty_reason': gq.difficulty_reason,
                        'quality_score': gq.quality_score,
                        'quality_notes': gq.quality_notes,
                        'is_approved': gq.is_approved,
                    }
                    for gq in gp.questions.order_by('order')
                ],
            }
            for gp in GeneratedPaper.objects.order_by('id')
        ],
        'translation_practices': [
            {
                'sentence_ref': _sentence_key(tp.sentence),
                'user_translation': tp.user_translation,
                'score_json': tp.score_json,
                'feedback': tp.feedback,
                'duration_seconds': tp.duration_seconds,
                'error_tags': tp.error_tags,
                'next_review_date': _date_iso(tp.next_review_date),
                'consecutive_correct': tp.consecutive_correct,
                'created_at': _dt_iso(tp.created_at),
            }
            for tp in TranslationPractice.objects.select_related('sentence__question').order_by('id')
        ],
        'translation_favorites': [
            {
                'sentence_ref': _sentence_key(tf.sentence),
                'created_at': _dt_iso(tf.created_at),
            }
            for tf in TranslationFavorite.objects.select_related('sentence__question').order_by('id')
        ],
        'cet6_passages': [
            {
                'id': p.id,
                'question_key': _question_key(p.question),
                'source_type': p.source_type,
                'source_note': p.source_note,
                'source_zh': p.source_zh,
                'reference_en': p.reference_en,
                'topic_tags': p.topic_tags,
                'skill_tags': p.skill_tags,
                'key_points': p.key_points,
                'difficulty': p.difficulty,
                'verified': p.verified,
                'created_at': _dt_iso(p.created_at),
            }
            for p in Cet6TranslationPassage.objects.exclude(source_type='past_paper').select_related('question').order_by('id')
        ],
        'generated_cet6_papers': [
            {
                'title': gp.title,
                'mode': gp.mode,
                'config_json': gp.config_json,
                'target_words': [word_text_by_id[wid] for wid in (gp.target_word_ids or []) if wid in word_text_by_id],
                'status': gp.status,
                'error_message': gp.error_message,
                'retry_count': gp.retry_count,
                'duration_ms': gp.duration_ms,
                'raw_response': gp.raw_response,
                'model_id': gp.model_id,
                'prompt_hash': gp.prompt_hash,
                'created_at': _dt_iso(gp.created_at),
                'questions': [
                    {
                        'passage_id': gq.passage_id,
                        'order': gq.order,
                        'quality_score': gq.quality_score,
                        'quality_notes': gq.quality_notes,
                        'is_approved': gq.is_approved,
                    }
                    for gq in gp.questions.order_by('order')
                ],
            }
            for gp in GeneratedCet6Paper.objects.order_by('id')
        ],
        'cet6_practices': [
            {
                'passage_ref': (
                    {'kind': 'past_paper', 'question': _question_key(cp.passage.question), 'source_zh': cp.passage.source_zh}
                    if cp.passage.source_type == 'past_paper'
                    else {'kind': 'custom', 'old_id': cp.passage_id}
                ),
                'user_translation': cp.user_translation,
                'score_json': cp.score_json,
                'feedback': cp.feedback,
                'error_tags': cp.error_tags,
                'next_review_date': _date_iso(cp.next_review_date),
                'consecutive_correct': cp.consecutive_correct,
                'duration_seconds': cp.duration_seconds,
                'created_at': _dt_iso(cp.created_at),
            }
            for cp in Cet6TranslationPractice.objects.select_related('passage__question').order_by('id')
        ],
        'import_logs': [
            {
                'source': lg.source,
                'unit_number': lg.unit_number,
                'unit_name': lg.unit_name,
                'imported_count': lg.imported_count,
                'skipped_count': lg.skipped_count,
                'words_list': lg.words_list,
                'created_at': _dt_iso(lg.created_at),
            }
            for lg in ImportLog.objects.order_by('id')
        ],
        'learning_reports': [
            {
                'week_start': _date_iso(lr.week_start),
                'week_end': _date_iso(lr.week_end),
                'summary_json': lr.summary_json,
                'ai_comment': lr.ai_comment,
                'created_at': _dt_iso(lr.created_at),
            }
            for lr in LearningReport.objects.order_by('week_start')
        ],
        'pos_attempts': [
            {
                'word': pa.word.word if pa.word else None,
                'target_pos': pa.target_pos,
                'question_type': pa.question_type,
                'question': pa.question,
                'user_answer': pa.user_answer,
                'result': pa.result,
                'judged_by': pa.judged_by,
                'feedback': pa.feedback,
                'pending_review': pa.pending_review,
                'reason_code': pa.reason_code,
                'created_at': _dt_iso(pa.created_at),
            }
            for pa in PosLearningAttempt.objects.select_related('word').order_by('id')
        ],
        'pending_judgments': [
            {
                'word': pj.word.word if pj.word else None,
                'kind': pj.kind,
                'mode': pj.mode,
                'source': pj.source,
                'reason_code': pj.reason_code,
                'user_answer': pj.user_answer,
                'question': pj.question,
                'dedupe_key': pj.dedupe_key,
                'resolved': pj.resolved,
                'final_verdict': pj.final_verdict,
                'resolved_by': pj.resolved_by,
                'resolved_at': _dt_iso(pj.resolved_at),
                'applied': pj.applied,
                'created_at': _dt_iso(pj.created_at),
            }
            for pj in PendingJudgment.objects.select_related('word').order_by('id')
        ],
        'pos_lesson_caches': [
            {
                'word': pc.word.word if pc.word else None,
                'content': pc.content,
                'model_id': pc.model_id,
                'prompt_version': pc.prompt_version,
            }
            for pc in PosLessonCache.objects.select_related('word').order_by('id')
        ],
        'word_families': [
            {
                'key': f.key,
                'title': f.title,
                'description': f.description,
                'source': f.source,
                'confirmed_at': _dt_iso(f.confirmed_at),
                'members': [
                    {
                        'word': m.word.word if m.word else None,
                        'outside_word': m.outside_word,
                        'pos': m.pos,
                        'meaning': m.meaning,
                        'relation': m.relation,
                        'note': m.note,
                        'sort_order': m.sort_order,
                        'source': m.source,
                        'confirmed_at': _dt_iso(m.confirmed_at),
                    }
                    for m in f.members.select_related('word').order_by('sort_order', 'id')
                ],
                'patterns': [
                    {
                        'name': p.name,
                        'kind': p.kind,
                        'from_pos': p.from_pos,
                        'to_pos': p.to_pos,
                        'rule': p.rule,
                        'exception': p.exception,
                        'confidence': p.confidence,
                        'is_confirmed': p.is_confirmed,
                        'source': p.source,
                    }
                    for p in f.patterns.order_by('id')
                ],
                'relations': [
                    {
                        'word': r.word.word if r.word else None,
                        'related_word': r.related_word.word if r.related_word else None,
                        'outside_word': r.outside_word,
                        'rel_type': r.rel_type,
                        'note': r.note,
                        'confidence': r.confidence,
                        'is_confirmed': r.is_confirmed,
                        'source': r.source,
                    }
                    for r in f.relations.select_related('word', 'related_word').order_by('id')
                ],
            }
            for f in WordFamily.objects.order_by('id')
        ],
        'knowledge_feedback': [
            {
                'target_type': fb.target_type,
                'ref': _knowledge_feedback_ref(fb),
                'action': fb.action,
                'created_at': _dt_iso(fb.created_at),
            }
            for fb in KnowledgeFeedback.objects.order_by('id')
        ],
        'achievements': [
            {
                'key': ua.achievement.key,
                'unlocked_at': _dt_iso(ua.unlocked_at),
            }
            for ua in ach_qs.order_by('id')
        ],
        'ai_call_logs': [
            {
                'action': lg.action,
                'model_id': lg.model_id,
                'success': lg.success,
                'error': lg.error,
                'duration_ms': lg.duration_ms,
                'prompt_preview': lg.prompt_preview,
                'response_preview': lg.response_preview,
                'input_tokens': lg.input_tokens,
                'output_tokens': lg.output_tokens,
                'cost_usd': str(lg.cost_usd),
                'created_at': _dt_iso(lg.created_at),
            }
            for lg in AICallLog.objects.order_by('id')[:2000]
        ],
    }


def apply_workspace_snapshot(data, *, target_user_id=None, preserve_local_personal_keys=True,
                             sync_shared_catalog=False, desktop_upload=False):
    """Apply a full workspace snapshot cleanly to the active learning_db()."""
    if (not isinstance(data, dict) or data.get('schema') != SYNC_SCHEMA_VERSION
            or not isinstance(data.get('settings'), dict)
            or any(not isinstance(data.get(field), list)
                   for field in ('units', 'words', 'progress', 'study_records', 'notes'))):
        raise ValueError('同步数据格式无效')

    # A complete vocabulary snapshot also carries deletions. Reject malformed
    # identities before removing anything from the receiving workspace.
    unit_numbers = set()
    word_names = set()
    for unit in data['units']:
        if (not isinstance(unit, dict) or type(unit.get('number')) is not int
                or unit['number'] in unit_numbers):
            raise ValueError('同步单元格式无效')
        unit_numbers.add(unit['number'])
    for word in data['words']:
        name = word.get('word') if isinstance(word, dict) else None
        if (not isinstance(name, str) or not name.strip() or name != name.strip()
                or name in word_names or word.get('unit_number') not in unit_numbers):
            raise ValueError('同步词汇格式无效')
        word_names.add(name)
    if 'daily_articles' in data and not isinstance(data['daily_articles'], list):
        raise ValueError('同步文章格式无效')

    db = learning_db()
    connection = connections[db]

    with connection.cursor() as cur:
        cur.execute('PRAGMA foreign_keys = OFF')
    try:
        with transaction.atomic(using=db):
            # --- 0) Units & Words (upsert so custom words & edits sync both ways) ---
            unit_by_num = {u.number: u for u in Unit.objects.all()}
            for u in data.get('units', []):
                num = u.get('number')
                if num is None:
                    continue
                existing_u = unit_by_num.get(num)
                if existing_u is None:
                    existing_u = Unit.objects.create(
                        number=num,
                        name=u.get('name') or f'List {num}',
                        category=u.get('category', 'required'),
                        word_count=u.get('word_count', 0),
                    )
                    unit_by_num[num] = existing_u
                else:
                    changed = []
                    new_name = u.get('name') or existing_u.name
                    new_cat = u.get('category') or existing_u.category
                    new_wc = u.get('word_count', existing_u.word_count)
                    if existing_u.name != new_name:
                        existing_u.name = new_name
                        changed.append('name')
                    if existing_u.category != new_cat:
                        existing_u.category = new_cat
                        changed.append('category')
                    if existing_u.word_count != new_wc:
                        existing_u.word_count = new_wc
                        changed.append('word_count')
                    if changed:
                        existing_u.save(update_fields=changed)

            existing_words = {w.word: w for w in Word.objects.all()}
            fallback_unit = None
            for wd in data.get('words', []):
                wtext = (wd.get('word') or '').strip()
                if not wtext:
                    continue
                unit = unit_by_num.get(wd.get('unit_number'))
                if unit is None:
                    if fallback_unit is None:
                        next_num = (max(unit_by_num.keys()) if unit_by_num else 0) + 1
                        fallback_unit = Unit.objects.create(
                            number=next_num, name='导入词汇', category='advanced', word_count=0,
                        )
                        unit_by_num[next_num] = fallback_unit
                    unit = fallback_unit

                fields = {
                    'phonetic_us': wd.get('phonetic_us', '') or '',
                    'phonetic_uk': wd.get('phonetic_uk', '') or '',
                    'pos': wd.get('pos', '') or '',
                    'meanings': wd.get('meanings', '[]') or '[]',
                    'meanings_by_pos': wd.get('meanings_by_pos', '{}') or '{}',
                    'uncommon_meanings': wd.get('uncommon_meanings', '[]') or '[]',
                    'collocations': wd.get('collocations', '[]') or '[]',
                    'word_forms': wd.get('word_forms', '{}') or '{}',
                    'example_en': wd.get('example_en', '') or '',
                    'example_zh': wd.get('example_zh', '') or '',
                    'category': wd.get('category', 'advanced'),
                    'unit': unit,
                    'list_number': wd.get('list_number', 1) or 1,
                }
                obj = existing_words.get(wtext)
                if obj is None:
                    obj = Word.objects.create(word=wtext, **fields)
                    existing_words[wtext] = obj
                else:
                    changed = []
                    for k, v in fields.items():
                        attr = 'unit_id' if k == 'unit' else k
                        val = v.id if k == 'unit' else v
                        if getattr(obj, attr) != val:
                            setattr(obj, attr, val)
                            changed.append(attr)
                    if changed:
                        obj.save(update_fields=changed)

            Word.objects.exclude(word__in=word_names).delete()
            Unit.objects.exclude(number__in=unit_numbers).delete()
            # Derive counts from the resulting rows, including moved words.
            for unit in Unit.objects.all():
                actual_count = unit.words.count()
                if unit.word_count != actual_count:
                    unit.word_count = actual_count
                    unit.save(update_fields=['word_count'])
            word_id_map = {w.word: w.id for w in Word.objects.only('id', 'word')}

            if 'daily_articles' in data:
                restore_daily_articles(data['daily_articles'], word_id_map)

            # --- 1) AI Models ---
            personal_old_id_map = {}
            personal_key_map = {}
            existing_personal_secrets = {}
            if preserve_local_personal_keys:
                personal_models = AIModel.objects.filter(
                    shared_model_id__isnull=True, grant_id__isnull=True, desktop_remote_ref__isnull=True,
                )
                for m in personal_models:
                    existing_personal_secrets[_personal_model_key(m)] = (m.api_key, m.api_key_encrypted)

            if 'personal_ai_models' in data:
                personal_models.delete()
                for m in data['personal_ai_models']:
                    key_tuple = (
                        (m.get('provider') or 'custom').strip(),
                        (m.get('model_id') or '').strip(),
                        (m.get('base_url') or 'https://api.openai.com/v1').strip(),
                        (m.get('endpoint') or '').strip(),
                    )
                    if not key_tuple[1]:
                        continue
                    saved_plain, saved_enc = existing_personal_secrets.get(key_tuple, ('', ''))
                    obj = AIModel.objects.create(
                        provider=key_tuple[0] or 'custom',
                        model_id=key_tuple[1],
                        display_name=m.get('display_name', '') or '',
                        base_url=key_tuple[2] or 'https://api.openai.com/v1',
                        endpoint=key_tuple[3],
                        api_key=saved_plain,
                        api_key_encrypted=saved_enc,
                        context=m.get('context', '128K') or '128K',
                        vision=bool(m.get('vision', True)),
                        enabled=bool(m.get('enabled', True)),
                    )
                    if m.get('id'):
                        personal_old_id_map[m['id']] = obj.id
                    personal_key_map[key_tuple] = obj.id

            if sync_shared_catalog and 'shared_ai_models' in data:
                AIModel.objects.exclude(shared_model_id__isnull=True, grant_id__isnull=True).delete()
                for m in data['shared_ai_models']:
                    AIModel.objects.create(
                        shared_model_id=m.get('shared_model_id'),
                        grant_id=m.get('grant_id'),
                        provider=m.get('provider', 'custom') or 'custom',
                        model_id=m.get('model_id', ''),
                        display_name=m.get('display_name', '') or '',
                        base_url='',
                        endpoint='',
                        api_key='',
                        api_key_encrypted='',
                        context=m.get('context', '128K') or '128K',
                        vision=bool(m.get('vision', True)),
                        enabled=bool(m.get('enabled', True)),
                    )

            shared_id_map = dict(
                AIModel.objects.filter(shared_model_id__isnull=False).values_list('shared_model_id', 'id')
            )
            grant_id_map = dict(
                AIModel.objects.filter(grant_id__isnull=False).values_list('grant_id', 'id')
            )

            def _resolve_model_ref(ref):
                if not isinstance(ref, dict):
                    return None
                kind = ref.get('kind')
                if kind == 'shared':
                    return shared_id_map.get(ref.get('shared_model_id'))
                if kind == 'grant':
                    return grant_id_map.get(ref.get('grant_id'))
                if kind == 'personal':
                    if ref.get('old_id') in personal_old_id_map:
                        return personal_old_id_map[ref['old_id']]
                    key = tuple(ref.get('key') or ())
                    if len(key) == 4:
                        return personal_key_map.get(key)
                return None

            # --- 2) UserSettings ---
            if isinstance(data.get('settings'), dict):
                s = data['settings']
                sobj = UserSettings.get_settings()
                sobj.font_size = s.get('font_size', 'medium')
                sobj.dark_mode = bool(s.get('dark_mode', False))
                sobj.theme = s.get('theme', 'light')
                sobj.pronunciation_on = bool(s.get('pronunciation_on', True))
                sobj.auto_read = bool(s.get('auto_read', True))
                sobj.speech_rate = float(s.get('speech_rate', 1.0))
                sobj.voice_type = s.get('voice_type', 'us')
                sobj.daily_new_target = int(s.get('daily_new_target', 30))
                sobj.daily_review_target = int(s.get('daily_review_target', 50))
                sobj.batch_size = int(s.get('batch_size', 10))
                sobj.gate_answer_show = bool(s.get('gate_answer_show', True))
                if 'use_ai_meaning_check' in s:
                    sobj.use_ai_meaning_check = bool(s['use_ai_meaning_check'])
                if 'model_refs' in s:
                    refs = s['model_refs'] or {}
                    for field in _SETTINGS_MODEL_FIELDS:
                        setattr(sobj, f'{field}_id', _resolve_model_ref(refs.get(field)))
                sobj.save()

            # --- 3) StudyProgress ---
            if 'progress' in data:
                StudyProgress.objects.all().delete()
                bulk_prog = []
                for p in data['progress']:
                    wid = word_id_map.get(p.get('word'))
                    if not wid:
                        continue
                    bulk_prog.append(StudyProgress(
                        word_id=wid,
                        status=p.get('status', 'new'),
                        mastery_level=p.get('mastery_level', 0),
                        review_count=p.get('review_count', 0),
                        error_count=p.get('error_count', 0),
                        last_review=_parse_dt(p.get('last_review')),
                        next_review=_parse_d(p.get('next_review')),
                        is_today_new=bool(p.get('is_today_new', False)),
                        learned_date=_parse_d(p.get('learned_date')),
                        uncommon_pos=p.get('uncommon_pos', '[]'),
                        spelling_attempts=p.get('spelling_attempts', 0),
                        spelling_correct=p.get('spelling_correct', 0),
                        meaning_attempts=p.get('meaning_attempts', 0),
                        meaning_correct=p.get('meaning_correct', 0),
                        consecutive_correct=p.get('consecutive_correct', 0),
                        is_excluded=bool(p.get('is_excluded', False)),
                        manual_level=p.get('manual_level', 3),
                        risk_override=p.get('risk_override'),
                    ))
                StudyProgress.objects.bulk_create(bulk_prog, ignore_conflicts=True)

            # --- 4) StudyRecord ---
            if 'study_records' in data:
                records = StudyRecord.objects.all()
                trusted = set()
                if desktop_upload:
                    trusted = set(records.filter(is_imported=False).values_list(
                        'word_id', 'created_at', 'action', 'source', 'mode',
                    ))
                    records = records.filter(is_imported=True)
                records.delete()
                for r in data['study_records']:
                    wid = word_id_map.get(r.get('word'))
                    parsed_ca = _parse_dt(r.get('created_at'))
                    if not wid or not parsed_ca:
                        continue
                    action = r['action']
                    source = r.get('source', 'learn')
                    mode = r.get('mode', '')
                    if desktop_upload and (wid, parsed_ca, action, source, mode) in trusted:
                        continue
                    rec = StudyRecord.objects.create(
                        word_id=wid,
                        action=action,
                        source=source,
                        mode=mode,
                        is_imported=desktop_upload or bool(r.get('is_imported', False)),
                        mistake_type=r.get('mistake_type', ''),
                        error_detail=r.get('error_detail') or {},
                    )
                    StudyRecord.objects.filter(pk=rec.pk).update(created_at=parsed_ca)

            # --- 5) StudySession ---
            if 'study_sessions' in data:
                StudySession.objects.all().delete()
                for ss in data['study_sessions']:
                    d = _parse_d(ss.get('date'))
                    if not d:
                        continue
                    rec = StudySession.objects.create(
                        date=d,
                        mode=ss.get('mode', 'sequential'),
                        end_time=_parse_dt(ss.get('end_time')),
                        words_count=ss.get('words_count', 0),
                        correct_count=ss.get('correct_count', 0),
                    )
                    st = _parse_dt(ss.get('start_time'))
                    if st:
                        StudySession.objects.filter(pk=rec.pk).update(start_time=st)

            # --- 6) DailyCheckIn ---
            if 'checkins' in data:
                DailyCheckIn.objects.all().delete()
                for c in data['checkins']:
                    d = _parse_d(c.get('date'))
                    if not d:
                        continue
                    DailyCheckIn.objects.create(
                        date=d,
                        new_words_learned=c.get('new_words_learned', 0),
                        words_reviewed=c.get('words_reviewed', 0),
                        study_duration=c.get('study_duration', 0),
                        correct_rate=c.get('correct_rate', 0),
                        today_correct=c.get('today_correct', 0),
                        today_wrong=c.get('today_wrong', 0),
                        is_checked=bool(c.get('is_checked', False)),
                    )

            # --- 7) Favorites, Notes, QuickMemory, DailyPicks, PickRecords ---
            if 'favorites' in data:
                Favorite.objects.all().delete()
                for f in data['favorites']:
                    wid = word_id_map.get(f.get('word'))
                    if not wid:
                        continue
                    rec = Favorite.objects.create(word_id=wid)
                    ca = _parse_dt(f.get('created_at'))
                    if ca:
                        Favorite.objects.filter(pk=rec.pk).update(created_at=ca)

            if 'notes' in data:
                Note.objects.all().delete()
                for n in data['notes']:
                    wid = word_id_map.get(n.get('word'))
                    if wid:
                        Note.objects.create(word_id=wid, content=n.get('content', ''), page_number=n.get('page_number'))

            if 'quick_memories' in data:
                QuickMemory.objects.all().delete()
                for qm in data['quick_memories']:
                    wid = word_id_map.get(qm.get('word'))
                    if wid:
                        QuickMemory.objects.create(word_id=wid, content=qm.get('content', ''))

            if 'daily_picks' in data:
                DailyPick.objects.all().delete()
                for dp in data['daily_picks']:
                    wid = word_id_map.get(dp.get('word'))
                    d = _parse_d(dp.get('date')) or timezone.localdate()
                    if wid:
                        DailyPick.objects.get_or_create(date=d, word_id=wid)

            if 'pick_records' in data:
                PickRecord.objects.all().delete()
                for pr in data['pick_records']:
                    rec = PickRecord.objects.create(name=(pr.get('name') or '')[:100])
                    ca = _parse_dt(pr.get('created_at'))
                    if ca:
                        PickRecord.objects.filter(pk=rec.pk).update(created_at=ca)
                    members = []
                    for m in pr.get('words', []):
                        wid = word_id_map.get(m.get('word'))
                        if wid:
                            members.append(PickRecordWord(record=rec, word_id=wid, position=m.get('position', 0)))
                    PickRecordWord.objects.bulk_create(members, ignore_conflicts=True)

            # --- 8) Plans & Presets ---
            if 'plans' in data:
                StudyPlan.objects.all().delete()
                for p in data['plans']:
                    rec = StudyPlan.objects.create(
                        name=p['name'],
                        daily_new_words=p.get('daily_new_words', 30),
                        daily_review_count=p.get('daily_review_count', 50),
                        target_date=_parse_d(p.get('target_date')),
                        unit_range=p.get('unit_range', '[]'),
                        is_active=bool(p.get('is_active', False)),
                    )
                    sd = _parse_d(p.get('start_date'))
                    if sd:
                        StudyPlan.objects.filter(pk=rec.pk).update(start_date=sd)

            if 'presets' in data:
                StudyPreset.objects.all().delete()
                for p in data['presets']:
                    StudyPreset.objects.create(
                        name=p['name'],
                        preset_type=p['preset_type'],
                        params=p.get('params', {}),
                    )

            # --- 9) Conversations & ChatMessages ---
            conv_id_map = {}
            if 'conversations' in data:
                Conversation.objects.all().delete()
                for c in data['conversations']:
                    new_c = Conversation.objects.create(title=c.get('title', '新对话'))
                    ca = _parse_dt(c.get('created_at'))
                    if ca:
                        Conversation.objects.filter(pk=new_c.pk).update(created_at=ca)
                    if c.get('id'):
                        conv_id_map[c['id']] = new_c.id

            if 'chat_messages' in data:
                ChatMessage.objects.all().delete()
                for m in data['chat_messages']:
                    new_cid = conv_id_map.get(m.get('conversation_id'))
                    wid = word_id_map.get(m.get('word')) if m.get('word') else None
                    rec = ChatMessage.objects.create(
                        role=m['role'],
                        content=m['content'],
                        word_id=wid,
                        conversation_id=new_cid,
                        attachments=m.get('attachments', []),
                    )
                    ca = _parse_dt(m.get('created_at'))
                    if ca:
                        ChatMessage.objects.filter(pk=rec.pk).update(created_at=ca)

            # --- 10) Exam / Writing / Translation / CET6 ---
            exam_q_map = {
                (q.exam_type, q.year, q.question_type, q.genre or ''): q.id
                for q in ExamQuestion.objects.all()
            }

            if 'writing_practices' in data:
                wp_id_map = {}
                WritingPractice.objects.all().delete()
                for w in data['writing_practices']:
                    qkey = tuple(w.get('question_key') or ())
                    qid = exam_q_map.get(qkey) if len(qkey) == 4 else None
                    rec = WritingPractice.objects.create(
                        question_id=qid,
                        mode=w.get('mode', 'essay'),
                        source=w.get('source', 'ai'),
                        user_input=w.get('user_input', ''),
                        ai_output=w.get('ai_output', ''),
                        score_json=w.get('score_json', '{}'),
                        feedback=w.get('feedback', ''),
                    )
                    ca = _parse_dt(w.get('created_at'))
                    if ca:
                        WritingPractice.objects.filter(pk=rec.pk).update(created_at=ca)
                    if w.get('id'):
                        wp_id_map[w['id']] = rec.id
                if 'writing_phrases' in data:
                    WritingPhrase.objects.all().delete()
                    for p in data['writing_phrases']:
                        rec = WritingPhrase.objects.create(
                            practice_id=wp_id_map.get(p.get('practice_id')),
                            phrase=p['phrase'],
                            meaning=p.get('meaning', ''),
                            phrase_type=p.get('phrase_type', 'nice'),
                            is_collected=bool(p.get('is_collected', True)),
                        )
                        ca = _parse_dt(p.get('created_at'))
                        if ca:
                            WritingPhrase.objects.filter(pk=rec.pk).update(created_at=ca)

            sent_old_id_map = {}
            if 'custom_translation_sentences' in data:
                TranslationSentence.objects.exclude(source_type='past_paper').delete()
                for s in data['custom_translation_sentences']:
                    qkey = tuple(s.get('question_key') or ())
                    qid = exam_q_map.get(qkey) if len(qkey) == 4 else None
                    rec = TranslationSentence.objects.create(
                        question_id=qid,
                        order=s.get('order', 1),
                        sentence_en=s.get('sentence_en', ''),
                        sentence_zh=s.get('sentence_zh', ''),
                        difficulty=s.get('difficulty', 3),
                        syntax_tags=s.get('syntax_tags', []),
                        source_type=s.get('source_type', 'ai_generated'),
                        source_note=s.get('source_note', ''),
                        verified=bool(s.get('verified', False)),
                    )
                    if s.get('id'):
                        sent_old_id_map[s['id']] = rec.id

            if 'generated_papers' in data:
                GeneratedPaper.objects.all().delete()
                for gp in data['generated_papers']:
                    paper = GeneratedPaper.objects.create(
                        title=gp.get('title', ''),
                        mode=gp.get('mode', 'weakness'),
                        source=gp.get('source', 'ai'),
                        config_json=gp.get('config_json', {}),
                        target_word_ids=[word_id_map[w] for w in gp.get('target_words', []) if w in word_id_map],
                        syntax_tags=gp.get('syntax_tags', []),
                        difficulty=gp.get('difficulty', 3),
                        status=gp.get('status', 'ready'),
                        error_message=gp.get('error_message', ''),
                        retry_count=gp.get('retry_count', 0),
                        model_id=gp.get('model_id', ''),
                        prompt_hash=gp.get('prompt_hash', ''),
                        raw_response=gp.get('raw_response', ''),
                        duration_ms=gp.get('duration_ms'),
                    )
                    ca = _parse_dt(gp.get('created_at'))
                    if ca:
                        GeneratedPaper.objects.filter(pk=paper.pk).update(created_at=ca)
                    for gq in gp.get('questions', []):
                        sid = sent_old_id_map.get(gq.get('sentence_id'))
                        if not sid:
                            continue
                        GeneratedQuestion.objects.create(
                            paper=paper,
                            sentence_id=sid,
                            order=gq.get('order', 1),
                            syntax_tree_json=gq.get('syntax_tree_json', []),
                            target_word_ids=[word_id_map[w] for w in gq.get('target_words', []) if w in word_id_map],
                            difficulty=gq.get('difficulty', 3),
                            difficulty_reason=gq.get('difficulty_reason', ''),
                            quality_score=gq.get('quality_score'),
                            quality_notes=gq.get('quality_notes', ''),
                            is_approved=bool(gq.get('is_approved', True)),
                        )

            past_sent_map = {
                (
                    s.question.exam_type, s.question.year, s.question.question_type,
                    s.question.genre or '', s.order,
                ): s.id
                for s in TranslationSentence.objects.filter(source_type='past_paper').select_related('question')
                if s.question_id
            }

            def _resolve_sentence(ref):
                if not isinstance(ref, dict):
                    return None
                if ref.get('kind') == 'past_paper':
                    qk = tuple(ref.get('question') or ())
                    if len(qk) == 4:
                        return past_sent_map.get((*qk, ref.get('order')))
                    return None
                return sent_old_id_map.get(ref.get('old_id'))

            if 'translation_practices' in data:
                TranslationPractice.objects.all().delete()
                for tp in data['translation_practices']:
                    sid = _resolve_sentence(tp.get('sentence_ref'))
                    if not sid:
                        continue
                    rec = TranslationPractice.objects.create(
                        sentence_id=sid,
                        user_translation=tp.get('user_translation', ''),
                        score_json=tp.get('score_json', '{}'),
                        feedback=tp.get('feedback', ''),
                        duration_seconds=tp.get('duration_seconds', 0),
                        error_tags=tp.get('error_tags', []),
                        next_review_date=_parse_d(tp.get('next_review_date')),
                        consecutive_correct=tp.get('consecutive_correct', 0),
                    )
                    ca = _parse_dt(tp.get('created_at'))
                    if ca:
                        TranslationPractice.objects.filter(pk=rec.pk).update(created_at=ca)

            if 'translation_favorites' in data:
                TranslationFavorite.objects.all().delete()
                for tf in data['translation_favorites']:
                    sid = _resolve_sentence(tf.get('sentence_ref'))
                    if not sid:
                        continue
                    rec = TranslationFavorite.objects.create(sentence_id=sid)
                    ca = _parse_dt(tf.get('created_at'))
                    if ca:
                        TranslationFavorite.objects.filter(pk=rec.pk).update(created_at=ca)

            cet6_old_id_map = {}
            if 'cet6_passages' in data:
                Cet6TranslationPassage.objects.exclude(source_type='past_paper').delete()
                for p in data['cet6_passages']:
                    qkey = tuple(p.get('question_key') or ())
                    qid = exam_q_map.get(qkey) if len(qkey) == 4 else None
                    rec = Cet6TranslationPassage.objects.create(
                        question_id=qid,
                        source_type=p.get('source_type', 'ai_generated'),
                        source_note=p.get('source_note', ''),
                        source_zh=p.get('source_zh', ''),
                        reference_en=p.get('reference_en', ''),
                        topic_tags=p.get('topic_tags', []),
                        skill_tags=p.get('skill_tags', []),
                        key_points=p.get('key_points', []),
                        difficulty=p.get('difficulty', 3),
                        verified=bool(p.get('verified', False)),
                    )
                    ca = _parse_dt(p.get('created_at'))
                    if ca:
                        Cet6TranslationPassage.objects.filter(pk=rec.pk).update(created_at=ca)
                    if p.get('id'):
                        cet6_old_id_map[p['id']] = rec.id

            if 'generated_cet6_papers' in data:
                GeneratedCet6Paper.objects.all().delete()
                for gp in data['generated_cet6_papers']:
                    paper = GeneratedCet6Paper.objects.create(
                        title=gp.get('title', ''),
                        mode=gp.get('mode', 'weakness'),
                        config_json=gp.get('config_json', {}),
                        target_word_ids=[word_id_map[w] for w in gp.get('target_words', []) if w in word_id_map],
                        status=gp.get('status', 'ready'),
                        error_message=gp.get('error_message', ''),
                        retry_count=gp.get('retry_count', 0),
                        duration_ms=gp.get('duration_ms', 0),
                        raw_response=gp.get('raw_response', ''),
                        model_id=gp.get('model_id', ''),
                        prompt_hash=gp.get('prompt_hash', ''),
                    )
                    ca = _parse_dt(gp.get('created_at'))
                    if ca:
                        GeneratedCet6Paper.objects.filter(pk=paper.pk).update(created_at=ca)
                    for gq in gp.get('questions', []):
                        pid = cet6_old_id_map.get(gq.get('passage_id'))
                        if not pid:
                            continue
                        GeneratedCet6Question.objects.create(
                            paper=paper,
                            passage_id=pid,
                            order=gq.get('order', 1),
                            quality_score=gq.get('quality_score'),
                            quality_notes=gq.get('quality_notes', ''),
                            is_approved=bool(gq.get('is_approved', True)),
                        )

            past_cet6_map = {
                (
                    p.question.exam_type if p.question else '',
                    p.question.year if p.question else 0,
                    p.question.question_type if p.question else '',
                    p.question.genre if p.question else '',
                    p.source_zh,
                ): p.id
                for p in Cet6TranslationPassage.objects.filter(source_type='past_paper').select_related('question')
            }

            if 'cet6_practices' in data:
                Cet6TranslationPractice.objects.all().delete()
                for cp in data['cet6_practices']:
                    ref = cp.get('passage_ref') or {}
                    pid = None
                    if ref.get('kind') == 'past_paper':
                        qk = tuple(ref.get('question') or ('', 0, '', ''))
                        if len(qk) == 4:
                            pid = past_cet6_map.get((*qk, ref.get('source_zh', '')))
                    else:
                        pid = cet6_old_id_map.get(ref.get('old_id'))
                    if not pid:
                        continue
                    rec = Cet6TranslationPractice.objects.create(
                        passage_id=pid,
                        user_translation=cp.get('user_translation', ''),
                        score_json=cp.get('score_json', '{}'),
                        feedback=cp.get('feedback', ''),
                        error_tags=cp.get('error_tags', []),
                        next_review_date=_parse_d(cp.get('next_review_date')),
                        consecutive_correct=cp.get('consecutive_correct', 0),
                        duration_seconds=cp.get('duration_seconds', 0),
                    )
                    ca = _parse_dt(cp.get('created_at'))
                    if ca:
                        Cet6TranslationPractice.objects.filter(pk=rec.pk).update(created_at=ca)

            # --- 11) ImportLog, LearningReport, POS, PendingJudgment, WordFamily, KnowledgeFeedback ---
            if 'import_logs' in data:
                ImportLog.objects.all().delete()
                for lg in data['import_logs']:
                    rec = ImportLog.objects.create(
                        source=lg.get('source', 'text'),
                        unit_number=lg.get('unit_number', 99),
                        unit_name=lg.get('unit_name', ''),
                        imported_count=lg.get('imported_count', 0),
                        skipped_count=lg.get('skipped_count', 0),
                        words_list=lg.get('words_list', '[]'),
                    )
                    ca = _parse_dt(lg.get('created_at'))
                    if ca:
                        ImportLog.objects.filter(pk=rec.pk).update(created_at=ca)

            if 'learning_reports' in data:
                LearningReport.objects.all().delete()
                for lr in data['learning_reports']:
                    ws = _parse_d(lr.get('week_start'))
                    we = _parse_d(lr.get('week_end'))
                    if ws and we:
                        LearningReport.objects.create(
                            week_start=ws, week_end=we,
                            summary_json=lr.get('summary_json', '{}'),
                            ai_comment=lr.get('ai_comment', ''),
                        )

            if 'pos_attempts' in data:
                PosLearningAttempt.objects.all().delete()
                for pa in data['pos_attempts']:
                    wid = word_id_map.get(pa.get('word'))
                    if not wid:
                        continue
                    rec = PosLearningAttempt.objects.create(
                        word_id=wid,
                        target_pos=pa.get('target_pos', ''),
                        question_type=pa.get('question_type', 'pos_choice'),
                        question=pa.get('question', {}),
                        user_answer=pa.get('user_answer', ''),
                        result=pa.get('result', ''),
                        judged_by=pa.get('judged_by', ''),
                        feedback=pa.get('feedback', ''),
                        pending_review=bool(pa.get('pending_review', False)),
                        reason_code=pa.get('reason_code', ''),
                    )
                    ca = _parse_dt(pa.get('created_at'))
                    if ca:
                        PosLearningAttempt.objects.filter(pk=rec.pk).update(created_at=ca)

            if 'pending_judgments' in data:
                PendingJudgment.objects.all().delete()
                for pj in data['pending_judgments']:
                    wid = word_id_map.get(pj.get('word'))
                    if not wid:
                        continue
                    rec = PendingJudgment.objects.create(
                        word_id=wid,
                        kind=pj.get('kind', 'meaning'),
                        mode=pj.get('mode', ''),
                        source=pj.get('source', 'learn'),
                        reason_code=pj.get('reason_code', ''),
                        user_answer=pj.get('user_answer', ''),
                        dedupe_key=pj.get('dedupe_key', ''),
                        question=pj.get('question') or {},
                        resolved=bool(pj.get('resolved', False)),
                        final_verdict=pj.get('final_verdict', ''),
                        resolved_by=pj.get('resolved_by', ''),
                        resolved_at=_parse_dt(pj.get('resolved_at')),
                        applied=bool(pj.get('applied', False)),
                    )
                    ca = _parse_dt(pj.get('created_at'))
                    if ca:
                        PendingJudgment.objects.filter(pk=rec.pk).update(created_at=ca)

            if 'pos_lesson_caches' in data:
                PosLessonCache.objects.all().delete()
                for pc in data['pos_lesson_caches']:
                    wid = word_id_map.get(pc.get('word'))
                    if wid:
                        PosLessonCache.objects.create(
                            word_id=wid,
                            content=pc.get('content', {}),
                            model_id=pc.get('model_id', ''),
                            prompt_version=pc.get('prompt_version', '1'),
                        )

            if 'word_families' in data:
                WordFamily.objects.all().delete()
                WordFormationPattern.objects.filter(family__isnull=False).delete()
                WordRelation.objects.filter(family__isnull=False).delete()
                for fam in data['word_families']:
                    f = WordFamily.objects.create(
                        key=fam.get('key', ''),
                        title=fam.get('title', ''),
                        description=fam.get('description', ''),
                        source=fam.get('source', 'manual'),
                        confirmed_at=_parse_dt(fam.get('confirmed_at')),
                    )
                    for i, m in enumerate(fam.get('members', [])):
                        mw = m.get('word')
                        wid = word_id_map.get(mw) if mw else None
                        WordFamilyMember.objects.create(
                            family=f,
                            word_id=wid,
                            outside_word='' if wid else (m.get('outside_word') or (mw or '')),
                            pos=m.get('pos', ''),
                            meaning=m.get('meaning', ''),
                            relation=m.get('relation', 'derived'),
                            note=m.get('note', ''),
                            sort_order=m.get('sort_order', i),
                            source=m.get('source', 'manual'),
                            confirmed_at=_parse_dt(m.get('confirmed_at')),
                        )
                    for p in fam.get('patterns', []):
                        WordFormationPattern.objects.create(
                            family=f,
                            name=p.get('name', ''),
                            kind=p.get('kind', 'suffix'),
                            from_pos=p.get('from_pos', ''),
                            to_pos=p.get('to_pos', ''),
                            rule=p.get('rule', ''),
                            exception=p.get('exception', ''),
                            confidence=p.get('confidence', 1.0),
                            is_confirmed=bool(p.get('is_confirmed', True)),
                            source=p.get('source', 'manual'),
                        )
                    for r in fam.get('relations', []):
                        from_id = word_id_map.get(r.get('word'))
                        if not from_id:
                            continue
                        rel_w = r.get('related_word')
                        rel_id = word_id_map.get(rel_w) if rel_w else None
                        WordRelation.objects.create(
                            family=f,
                            word_id=from_id,
                            related_word_id=rel_id,
                            outside_word='' if rel_id else (r.get('outside_word') or (rel_w or '')),
                            rel_type=r.get('rel_type', 'confusing'),
                            note=r.get('note', ''),
                            confidence=r.get('confidence', 1.0),
                            is_confirmed=bool(r.get('is_confirmed', True)),
                            source=r.get('source', 'manual'),
                        )

            if 'knowledge_feedback' in data:
                KnowledgeFeedback.objects.all().delete()
                for fb in data['knowledge_feedback']:
                    tt = fb.get('target_type')
                    ref = fb.get('ref') or {}
                    tid = _resolve_fb_target(tt, ref, word_id_map)
                    if tid is not None:
                        KnowledgeFeedback.objects.create(target_type=tt, target_id=tid, action=fb.get('action', 'focus'))

            # --- 12) Achievements ---
            if 'achievements' in data:
                from words.achievements import init_default_achievements
                init_default_achievements()
                UserModel = get_user_model()
                if target_user_id is not None:
                    ach_user, _ = UserModel.objects.using(db).get_or_create(
                        pk=target_user_id,
                        defaults={'username': f'learner-{target_user_id}', 'password': '!', 'is_active': False},
                    )
                else:
                    ach_user, _ = UserModel.objects.using(db).get_or_create(
                        id=1, defaults={'username': 'local_user', 'is_active': False},
                    )
                if not desktop_upload:
                    UserAchievement.objects.filter(user=ach_user).delete()
                ach_map = {a.key: a for a in Achievement.objects.all()}
                for ua in data['achievements']:
                    ach = ach_map.get(ua.get('key'))
                    if not ach:
                        continue
                    rec, created = UserAchievement.objects.get_or_create(
                        user=ach_user, achievement=ach, defaults={'celebrated_at': timezone.now()},
                    )
                    ut = _parse_dt(ua.get('unlocked_at'))
                    if ut and created:
                        UserAchievement.objects.filter(pk=rec.pk).update(unlocked_at=ut)

            # --- 13) AICallLog ---
            if 'ai_call_logs' in data:
                AICallLog.objects.all().delete()
                for lg in data['ai_call_logs']:
                    rec = AICallLog.objects.create(
                        action=lg.get('action', 'exam_generate'),
                        model_id=lg.get('model_id', ''),
                        success=bool(lg.get('success', True)),
                        error=lg.get('error', ''),
                        duration_ms=lg.get('duration_ms', 0),
                        prompt_preview=lg.get('prompt_preview', ''),
                        response_preview=lg.get('response_preview', ''),
                        input_tokens=lg.get('input_tokens', 0),
                        output_tokens=lg.get('output_tokens', 0),
                        cost_usd=lg.get('cost_usd', 0),
                    )
                    ca = _parse_dt(lg.get('created_at'))
                    if ca:
                        AICallLog.objects.filter(pk=rec.pk).update(created_at=ca)

            connection.check_constraints()
    finally:
        with connection.cursor() as cur2:
            cur2.execute('PRAGMA foreign_keys = ON')


def _resolve_fb_target(tt, ref, word_id_map):
    if tt == 'word':
        return word_id_map.get(ref.get('word', ''))
    if tt == 'family':
        key = ref.get('key')
        return WordFamily.objects.filter(key=key).values_list('id', flat=True).first() if key else None
    family = WordFamily.objects.filter(key=ref.get('family_key') or '').first()
    if family is None:
        return None
    if tt == 'member':
        wordtext = ref.get('word')
        wid = word_id_map.get(wordtext) if wordtext else None
        qs = family.members.all()
        qs = qs.filter(word_id=wid) if wid is not None else qs.filter(outside_word=ref.get('outside_word') or '')
        if ref.get('relation'):
            qs = qs.filter(relation=ref['relation'])
        if ref.get('pos'):
            qs = qs.filter(pos=ref['pos'])
        return qs.values_list('id', flat=True).first()
    if tt == 'pattern':
        return family.patterns.filter(
            name=ref.get('name') or '', kind=ref.get('kind') or ''
        ).values_list('id', flat=True).first()
    if tt == 'relation':
        wordtext = ref.get('word')
        wid = word_id_map.get(wordtext) if wordtext else None
        if wid is None:
            return None
        qs = family.relations.filter(word_id=wid)
        if ref.get('rel_type'):
            qs = qs.filter(rel_type=ref['rel_type'])
        related = ref.get('related_word')
        if related:
            qs = qs.filter(related_word_id=word_id_map.get(related))
        else:
            qs = qs.filter(outside_word=ref.get('outside_word') or '')
        return qs.values_list('id', flat=True).first()
    return None
