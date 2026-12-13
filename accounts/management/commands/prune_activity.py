from django.core.management.base import BaseCommand

from accounts.activity import prune_activity


class Command(BaseCommand):
    help = '清理过期的 API 调用状态和登录日志。'

    def handle(self, *args, **options):
        prune_activity()
