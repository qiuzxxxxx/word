import uuid

from django.conf import settings
from django.db import models


class Account(models.Model):
    class WelcomeStep(models.TextChoices):
        AGREEMENT = 'agreement', '使用协议'
        GUIDE = 'guide', '使用指南'
        DONE = '', '已完成'

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, primary_key=True)
    nickname = models.CharField(max_length=32, blank=True, default='')
    email = models.EmailField(null=True, blank=True)
    login_id = models.CharField(max_length=64, blank=True)
    web_last_seen_at = models.DateTimeField(null=True, blank=True, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    ban_reason = models.CharField(max_length=200, blank=True, default='')
    privacy_agreed_version = models.CharField(max_length=20, blank=True)
    privacy_agreed_hash = models.CharField(max_length=64, blank=True)
    privacy_agreed_at = models.DateTimeField(null=True, blank=True)
    welcome_step = models.CharField(max_length=9, choices=WelcomeStep.choices, default=WelcomeStep.DONE, blank=True)
    announcement_pending = models.BooleanField(default=False)
    leaderboard_opt_in = models.BooleanField(default=False)
    leaderboard_share_details = models.BooleanField(default=False)
    worn_achievement_revision = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['email'], condition=models.Q(deleted_at__isnull=True),
                name='account_unique_current_email',
            ),
        ]


class LearnResume(models.Model):
    account = models.OneToOneField(Account, on_delete=models.CASCADE, primary_key=True)
    revision = models.UUIDField(editable=False)
    snapshot = models.JSONField(null=True)
    updated_at = models.DateTimeField(auto_now=True)


class ReviewResume(models.Model):
    account = models.OneToOneField(Account, on_delete=models.CASCADE, primary_key=True)
    revision = models.UUIDField(editable=False)
    snapshot = models.JSONField(null=True)
    updated_at = models.DateTimeField(auto_now=True)


class WorkspaceSyncState(models.Model):
    account = models.OneToOneField(Account, on_delete=models.CASCADE, primary_key=True, related_name='sync_state')
    revision = models.UUIDField(default=uuid.uuid4)
    updated_at = models.DateTimeField(auto_now=True)


class DesktopSession(models.Model):
    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name='desktop_sessions')
    jti = models.CharField(max_length=64, unique=True)
    device_name = models.CharField(max_length=120, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(auto_now=True, db_index=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=['account', 'revoked_at'])]


class AccountAvatar(models.Model):
    account = models.OneToOneField(Account, on_delete=models.CASCADE, primary_key=True)
    version = models.UUIDField(default=uuid.uuid4, editable=False)
    image = models.BinaryField()


class SiteState(models.Model):
    maintenance = models.BooleanField(default=False)
    message = models.CharField(max_length=400, blank=True)
    leaderboard_enabled = models.BooleanField(default=True)
    registration_open = models.BooleanField(default=True)


class Announcement(models.Model):
    title = models.CharField(max_length=100)
    body = models.TextField(max_length=3000)
    published = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at', '-pk']


class SharedModel(models.Model):
    name = models.CharField(max_length=100)
    model_id = models.CharField(max_length=100)
    endpoint = models.URLField(max_length=500)
    encrypted_key = models.TextField()
    enabled = models.BooleanField(default=True)
    vision = models.BooleanField(default=False)
    per_user_daily = models.PositiveIntegerField(default=20)
    daily_total = models.PositiveIntegerField(default=300)


class SharedUsage(models.Model):
    model = models.ForeignKey(SharedModel, on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    day = models.DateField()
    count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['model', 'day', 'user'], name='shared_model_daily_user')]


class ApiCallEvent(models.Model):
    class Source(models.TextChoices):
        PUBLIC = 'public', '公共模型'
        PRIVATE = 'private', '个人模型'
        PROBE = 'probe', '管理员测试'
        GRANT = 'grant', '专属激励'

    class Result(models.TextChoices):
        SUCCESS = 'success', '成功'
        HTTP_ERROR = 'http_error', 'HTTP 错误'
        TIMEOUT = 'timeout', '超时'
        NETWORK = 'network', '连接失败'
        LIMITED = 'limited', '站内额度用尽'
        UNAVAILABLE = 'unavailable', '配置不可用'
        ERROR = 'error', '处理失败'

    account = models.ForeignKey(Account, on_delete=models.SET_NULL, null=True)
    source = models.CharField(max_length=10, choices=Source.choices)
    model_label = models.CharField(max_length=100, blank=True)
    result = models.CharField(max_length=12, choices=Result.choices)
    http_status = models.PositiveSmallIntegerField(null=True)
    duration_ms = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)


class LoginEvent(models.Model):
    class Result(models.TextChoices):
        SUCCESS = 'success', '登录成功'
        FAILED = 'failed', '登录失败'
        BLOCKED = 'blocked', '登录受限'

    account = models.ForeignKey(Account, on_delete=models.SET_NULL, null=True)
    username = models.CharField(max_length=150, blank=True)
    result = models.CharField(max_length=10, choices=Result.choices)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)


class EmailCode(models.Model):
    email = models.EmailField(primary_key=True)
    digest = models.CharField(max_length=64)
    expires_at = models.DateTimeField(db_index=True)
    sent_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)


class AccountEmailCode(models.Model):
    class Purpose(models.TextChoices):
        OLD = 'old-email', '旧邮箱验证'
        NEW = 'new-email', '新邮箱验证'

    account = models.ForeignKey(Account, on_delete=models.CASCADE)
    purpose = models.CharField(max_length=12, choices=Purpose.choices)
    email = models.EmailField()
    scope = models.CharField(max_length=64)
    digest = models.CharField(max_length=64)
    sent_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    verified = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['account', 'purpose'], name='account_email_code_purpose')]


class MailLimit(models.Model):
    key = models.CharField(max_length=90, primary_key=True)
    until = models.DateTimeField(db_index=True)
    count = models.PositiveSmallIntegerField(default=0)


class SupportMessage(models.Model):
    class Category(models.TextChoices):
        EMAIL_ACCESS = 'email-access', '无法访问旧邮箱'
        QUESTION = 'question', '其他问题'
        SUGGESTION = 'suggestion', '功能建议'

    account = models.ForeignKey(Account, on_delete=models.CASCADE)
    category = models.CharField(max_length=16, choices=Category.choices)
    contact = models.CharField(max_length=150)
    body = models.TextField(max_length=3000)
    is_public = models.BooleanField(default=False)
    admin_reply = models.TextField(max_length=3000, blank=True, default='')
    replied_at = models.DateTimeField(null=True, blank=True)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class Meta:
        ordering = ['-created_at', '-pk']


class IncentiveModel(models.Model):
    name = models.CharField(max_length=100)
    model_id = models.CharField(max_length=100)
    endpoint = models.URLField(max_length=500)
    encrypted_key = models.TextField()
    enabled = models.BooleanField(default=True)
    vision = models.BooleanField(default=False)
    default_daily_limit = models.PositiveIntegerField(default=50)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at', '-pk']


class UserTokenGrant(models.Model):
    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name='token_grants')
    shared_model = models.ForeignKey(SharedModel, null=True, blank=True, on_delete=models.SET_NULL, related_name='user_grants')
    incentive_model = models.ForeignKey(IncentiveModel, null=True, blank=True, on_delete=models.SET_NULL, related_name='user_grants')
    name = models.CharField(max_length=100, default='专属激励模型')
    model_id = models.CharField(max_length=100)
    endpoint = models.URLField(max_length=500)
    encrypted_key = models.TextField(blank=True, default='')
    daily_limit = models.PositiveIntegerField(default=50)
    enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at', '-pk']


class TokenGrantApplication(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', '待审核'
        APPROVED = 'approved', '已通过'
        REJECTED = 'rejected', '已拒绝'

    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name='grant_applications')
    reason = models.TextField(max_length=1000, blank=True, default='')
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    admin_reply = models.TextField(max_length=1000, blank=True, default='')
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']


class UserTokenUsage(models.Model):
    grant = models.ForeignKey(UserTokenGrant, on_delete=models.CASCADE, related_name='usages')
    day = models.DateField(db_index=True)
    count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['grant', 'day'], name='user_token_grant_daily_usage')]
