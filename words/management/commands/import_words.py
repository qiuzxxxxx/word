"""
管理命令：从 JSON 文件导入考研词库数据
用法：python manage.py import_words data/hongbaoshu.json
"""
import json
import re
from django.core.management.base import BaseCommand, CommandError
from django.db import router, transaction
from django.db.models import Count, Max
from words.models import Unit, Word
from words.views import normalize_word_data, ai_complete_words


def clean_unit_name(name, number):
    """清理单元名称：去除 'Unit1---3' 这类合并命名中的连字符堆叠"""
    if not name:
        return f'Unit{number}'
    name = name.strip()
    # 形如 Unit1---3 / Unit8--9 / List 1-3 的合并命名，规范为起始编号
    m = re.match(r'^(Unit|List)\s*\d+\s*[-—–]+', name, re.IGNORECASE)
    if m:
        return f'Unit{number}'
    return name


def word_fields(normalized):
    fields = dict(normalized)
    for key in ('meanings', 'meanings_by_pos', 'uncommon_meanings', 'collocations', 'word_forms'):
        fields[key] = json.dumps(fields[key], ensure_ascii=False)
    return fields


def fill_examples(word, source):
    """Fill missing fields only when both texts will belong to the same pair."""
    english = source.get('example_en', '').strip()
    chinese = source.get('example_zh', '').strip()
    old_english = word.example_en.strip()
    old_chinese = word.example_zh.strip()
    if not (english and chinese) or (old_english and old_chinese):
        return False
    if (old_english and old_english != english) or (old_chinese and old_chinese != chinese):
        return False
    word.example_en = word.example_en if old_english else english
    word.example_zh = word.example_zh if old_chinese else chinese
    return True


class Command(BaseCommand):
    help = '从 JSON 文件导入考研词库数据'

    def add_arguments(self, parser):
        parser.add_argument('json_file', type=str, help='JSON 文件路径')
        parser.add_argument('--clear', action='store_true', help='导入前清空现有数据')
        parser.add_argument('--skip-ai', action='store_true', help='只导入词库，不调用 AI 补全')
        parser.add_argument('--merge-builtin', action='store_true', help='增量添加内置基础词和缺失的内置例句')

    def handle(self, *args, **options):
        json_file = options['json_file']
        clear = options['clear']

        try:
            with open(json_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except FileNotFoundError:
            raise CommandError(f'文件不存在: {json_file}')
        except json.JSONDecodeError as e:
            raise CommandError(f'JSON 解析错误: {e}')

        units_data = data.get('units', [])
        if not units_data:
            raise CommandError('JSON 数据中没有 units 字段')

        if options['merge_builtin']:
            if clear:
                raise CommandError('增量导入不能与 --clear 同时使用')
            self.merge_builtin(units_data)
            return

        if clear:
            self.stdout.write(self.style.WARNING('清空现有单词和单元数据...'))
            Word.objects.all().delete()
            Unit.objects.all().delete()

        total_units = 0
        total_words = 0
        skipped = 0
        created_words = []

        for unit_data in units_data:
            unit_number = unit_data.get('number', 0)
            unit_name = clean_unit_name(unit_data.get('name', ''), unit_number)
            unit_category = unit_data.get('category', 'required')

            # 创建或更新单元
            unit, created = Unit.objects.update_or_create(
                number=unit_number,
                defaults={
                    'name': unit_name,
                    'category': unit_category,
                }
            )

            if created:
                total_units += 1

            next_list_number = (unit.words.aggregate(m=Max('list_number'))['m'] or 0) + 1

            # 导入单词
            words_list = unit_data.get('words', [])
            for word_data in words_list:
                nd = normalize_word_data(word_data)
                if not nd:
                    skipped += 1
                    continue

                existing = Word.objects.filter(word__iexact=nd['word']).first()
                if existing:
                    self.stdout.write(self.style.WARNING(f'跳过重复单词: {nd["word"]}'))
                    skipped += 1
                    continue

                created_word = Word.objects.create(
                    **word_fields(nd),
                    category=word_data.get('category', unit_category),
                    unit=unit,
                    list_number=next_list_number,
                )
                created_words.append(created_word)
                next_list_number += 1
                total_words += 1

            # 更新单元词数
            unit.word_count = unit.words.count()
            unit.save()

            self.stdout.write(f'  List {unit_number}: {unit.words.count()} 个单词')

        # 导入后自动 AI 补全（按词性释义 + 例句），失败不影响导入结果
        if created_words and not options['skip_ai']:
            try:
                ai_complete_words(created_words)
            except Exception:
                pass

        self.stdout.write(self.style.SUCCESS(
            f'\n导入完成！\n'
            f'  新建单元: {total_units}\n'
            f'  导入单词: {total_words}\n'
            f'  跳过重复: {skipped}'
        ))

    def merge_builtin(self, units_data):
        alias = router.db_for_write(Word)
        with transaction.atomic(using=alias):
            existing_words = {}
            word_rows = Word.objects.using(alias).only('word', 'category', 'example_en', 'example_zh').order_by('pk')
            for word in word_rows:
                existing_words.setdefault(word.word.casefold(), word)

            units = Unit.objects.using(alias)
            by_number = {unit.number: unit for unit in units}
            basics_by_name = {unit.name: unit for unit in reversed(list(by_number.values())) if unit.category == 'basic'}
            reserve_above = max([*by_number, *(item['number'] for item in units_data)])
            added = 0
            examples = []

            for item in units_data:
                category = item['category']
                new_words = []
                for source in item['words']:
                    key = source['word'].strip().casefold()
                    if key in existing_words:
                        word = existing_words[key]
                        if word is not None and word.category == category and fill_examples(word, source):
                            examples.append(word)
                    elif category == 'basic':
                        normalized = normalize_word_data(source)
                        if normalized:
                            new_words.append(word_fields(normalized))
                            existing_words[key] = None

                if not new_words:
                    continue
                number = item['number']
                name = clean_unit_name(item.get('name', ''), number)
                unit = by_number.get(number)
                if unit is None or (unit.name, unit.category) != (name, 'basic'):
                    unit = basics_by_name.get(name)
                if unit is None:
                    # Existing unit numbers can be embedded in personal study plans.
                    if number in by_number:
                        reserve_above += 1
                        number = reserve_above
                    unit = units.create(number=number, name=name, category='basic')
                    by_number[number] = unit
                    basics_by_name[name] = unit

                stats = Word.objects.using(alias).filter(unit=unit).aggregate(count=Count('pk'), last=Max('list_number'))
                first_number = (stats['last'] or 0) + 1
                Word.objects.using(alias).bulk_create([
                    Word(**fields, unit=unit, category='basic', list_number=number)
                    for number, fields in enumerate(new_words, first_number)
                ])
                unit.word_count = stats['count'] + len(new_words)
                unit.save(using=alias, update_fields=['word_count'])
                added += len(new_words)

            Word.objects.using(alias).bulk_update(examples, ['example_en', 'example_zh'])
        self.stdout.write(self.style.SUCCESS(f'词库增量更新完成，新增基础词 {added}，补齐例句 {len(examples)}。'))
